import json
import re
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Any, List, Optional, Tuple

_TW_TZ = timezone(timedelta(hours=8))
import requests
from bs4 import BeautifulSoup
import numpy as np
import yfinance as yf

logger = logging.getLogger(__name__)

# 週期天數對應 Moneydj URL 參數碼
PERIOD_CODE_MAP = {
    1: "1",
    5: "2",
    10: "3",
    20: "4",
    40: "5",
    60: "6",
    120: "7",
    240: "8",
}

def _clean_number(val_str: str) -> float:
    """清理包含逗號或百分比的字串並轉為浮點數"""
    if not val_str:
        return 0.0
    cleaned = str(val_str).replace(",", "").replace("%", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0

_BLOCKED_HOSTS: set = set()

# MoneyDJ / Sysjust 同源券商分點多鏡像池（均實測支援 zco/zco0/zcl/zcn/zch/zgb0）
# 注意：jdata.yuanta.com.tw 在 zcl/zcn/zch/zgb0 回傳 404，不得放入共享鏡像池。
MONEYDJ_MIRRORS: Tuple[str, ...] = (
    "djinfo.cathaysec.com.tw",
    "5850web.moneydj.com",
    "kgieworld.moneydj.com",
    "concords.moneydj.com",
    "pscnetinvest.moneydj.com",
    "newjust.masterlink.com.tw",
)
_PREFERRED_MONEYDJ_MIRROR: Optional[str] = None
_DEAD_MONEYDJ_MIRRORS: set = set()


def reset_moneydj_mirror_state() -> None:
    """重置 MoneyDJ 多鏡像偏好與熔斷狀態（供單元測試隔離使用）"""
    global _PREFERRED_MONEYDJ_MIRROR
    _PREFERRED_MONEYDJ_MIRROR = None
    _DEAD_MONEYDJ_MIRRORS.clear()


def _safe_get(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 15, retries: int = 2) -> Optional[requests.Response]:
    """具備自動重試與 DNS/410 熔斷機制的 HTTP GET"""
    from urllib.parse import urlparse
    host = urlparse(url).netloc
    if host in _BLOCKED_HOSTS:
        return None
    if headers is None:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp
            if resp.status_code == 410:
                _BLOCKED_HOSTS.add(host)
                logger.warning(f"🌐 [410 熔斷] {host} 已永久下線 (HTTP 410)，本次執行不再重試")
                return None
            logger.warning(f"請求 {url} 回傳狀態碼: {resp.status_code} (嘗試 {attempt + 1}/{retries + 1})")
        except Exception as e:
            if "NameResolutionError" in str(e) or "Failed to resolve" in str(e):
                _BLOCKED_HOSTS.add(host)
                logger.warning(f"🌐 [DNS 熔斷] 無法解析 {host}，本次執行後續請求將直接切換備援資料源")
                return None
            if attempt == retries:
                logger.error(f"請求 {url} 失敗: {e}")
                return None
            time.sleep(1)
    return None


def fetch_moneydj_get(
    path_and_query: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 15,
    retries_per_host: int = 1,
    validator: Optional[Callable[[requests.Response], bool]] = None,
) -> Optional[requests.Response]:
    """
    對 MoneyDJ / Sysjust 同源鏡像池發送 GET，具備偏好鏡像記憶與自動熔斷容錯。
    - 遇 HTTP 410/403 或 DNS 解析失敗：立即標記熔斷並切換下一鏡像（不浪費時間重試）。
    - 遇 5xx、逾時、空頁或 validator 驗證失敗：最多重試 retries_per_host 次後切換下一鏡像。
    """
    global _PREFERRED_MONEYDJ_MIRROR
    if not path_and_query.startswith("/"):
        path_and_query = "/" + path_and_query
    if headers is None:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }

    candidates: List[str] = []
    if (
        _PREFERRED_MONEYDJ_MIRROR
        and _PREFERRED_MONEYDJ_MIRROR not in _DEAD_MONEYDJ_MIRRORS
        and _PREFERRED_MONEYDJ_MIRROR not in _BLOCKED_HOSTS
    ):
        candidates.append(_PREFERRED_MONEYDJ_MIRROR)
    for host in MONEYDJ_MIRRORS:
        if host not in candidates and host not in _DEAD_MONEYDJ_MIRRORS and host not in _BLOCKED_HOSTS:
            candidates.append(host)
    if not candidates:
        candidates = list(MONEYDJ_MIRRORS)

    for host in candidates:
        url = f"https://{host}{path_and_query}"
        for attempt in range(retries_per_host + 1):
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200 and len(resp.content) > 200:
                    if validator is None or validator(resp):
                        if _PREFERRED_MONEYDJ_MIRROR != host:
                            if _PREFERRED_MONEYDJ_MIRROR is not None:
                                logger.info(f"🔄 MoneyDJ 鏡像切換：{_PREFERRED_MONEYDJ_MIRROR} -> {host}")
                            _PREFERRED_MONEYDJ_MIRROR = host
                        return resp
                    logger.warning(f"MoneyDJ 鏡像 {host} 內容驗證未通過 ({path_and_query}, 嘗試 {attempt + 1}/{retries_per_host + 1})")
                elif resp.status_code in (410, 403):
                    _DEAD_MONEYDJ_MIRRORS.add(host)
                    logger.warning(f"🌐 [鏡像熔斷] {host} 回傳 HTTP {resp.status_code}，切換下一個 MoneyDJ 鏡像")
                    break
                else:
                    logger.warning(f"MoneyDJ 鏡像 {host} 回傳 HTTP {resp.status_code} (len={len(resp.content)}, 嘗試 {attempt + 1}/{retries_per_host + 1})")
            except Exception as e:
                err_s = str(e)
                if "NameResolutionError" in err_s or "Failed to resolve" in err_s:
                    _BLOCKED_HOSTS.add(host)
                    _DEAD_MONEYDJ_MIRRORS.add(host)
                    logger.warning(f"🌐 [DNS 熔斷] 無法解析 {host}，切換下一個 MoneyDJ 鏡像")
                    break
                logger.warning(f"MoneyDJ 鏡像 {host} 請求異常 ({attempt + 1}/{retries_per_host + 1}): {e}")
            if attempt < retries_per_host:
                time.sleep(0.5)
    logger.error(f"所有 MoneyDJ 鏡像皆無法取得：{path_and_query}")
    return None


def roc_to_iso(roc_date: str) -> str:
    """民國日期 (115/10/15) 或西元斜線日期 (2026/10/15) 轉西元 ISO 日期 (2026-10-15)；格式不符時回傳空字串"""
    m = re.match(r"^\s*(\d{2,4})[/\-](\d{1,2})[/\-](\d{1,2})\s*$", str(roc_date or ""))
    if not m:
        return ""
    y = int(m.group(1))
    if y < 1911:
        y += 1911
    return f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def _extract_moneydj_trade_date(html: str) -> Optional[str]:
    """萃取 MoneyDJ 分點頁面資料日期 (YYYY-MM-DD)，阻擋故障頁 toDay 誤抓假日"""
    import datetime as _dt
    m = re.search(r"最後更新日?：(\d{4})/(\d{1,2})/(\d{1,2})", html)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            _dt.date(y, mo, d)
            return f"{y:04d}-{mo:02d}-{d:02d}"
        except ValueError:
            return None
    m2 = re.search(r"toDay\s*=\s*'(\d{4})/(\d{1,2})/(\d{1,2})'", html)
    if m2 and ("合計買超張數" in html or "買超券商" in html):
        y, mo, d = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        try:
            dt_val = _dt.date(y, mo, d)
        except ValueError:
            return None
        if dt_val.weekday() < 5:
            return dt_val.isoformat()
    return None


def fetch_official_daily_quote(stock_id: str, target_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    抓取交易所官方日成交資料 (開高低收、成交股數)。
    若指定 target_date (YYYY-MM-DD)，優先匹配該日期，否則回傳最新一日。
    月初或跨月時自動回補上一個月份。先查證交所 (上市)，查無資料再查櫃買中心 (上櫃)。
    """
    import datetime as _dt
    tw_tz = _dt.timezone(_dt.timedelta(hours=8))
    base_date = _dt.datetime.now(tz=tw_tz).date()
    if target_date:
        try:
            base_date = _dt.date.fromisoformat(str(target_date).strip())
        except Exception:
            pass
    prev_month_date = base_date.replace(day=1) - _dt.timedelta(days=1)
    query_dates = [base_date, prev_month_date]
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    def _num(s):
        v = _clean_number(str(s).replace("+", ""))
        return v

    def _pick_row(rows):
        if target_date:
            matched = [r for r in rows if roc_to_iso(r[0]) == target_date]
            if matched:
                return matched[-1]
            le_rows = [r for r in rows if roc_to_iso(r[0]) and roc_to_iso(r[0]) <= target_date]
            if le_rows:
                return le_rows[-1]
            return None
        return rows[-1] if rows else None

    # 1. TWSE 上市
    for qd in query_dates:
        try:
            url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?date={qd:%Y%m%d}&stockNo={stock_id}&response=json"
            r = _safe_get(url, headers=headers, timeout=15, retries=1)
            if r is not None:
                j = r.json()
                rows = [row for row in (j.get("data") or []) if _num(row[6]) > 0]
                if j.get("stat") == "OK" and rows:
                    row = _pick_row(rows)
                    if row is not None:
                        return {
                            "date": roc_to_iso(row[0]),
                            "open": _num(row[3]), "high": _num(row[4]), "low": _num(row[5]), "close": _num(row[6]),
                            "volume_shares": _num(row[1]),
                            "source": "TWSE"
                        }
        except Exception as e:
            logger.debug(f"TWSE 官方行情抓取失敗 {stock_id} ({qd}): {e}")

    # 2. TPEx 上櫃
    for qd in query_dates:
        try:
            url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code={stock_id}&date={qd:%Y/%m/%d}&response=json"
            r = _safe_get(url, headers=headers, timeout=15, retries=1)
            if r is not None:
                tables = r.json().get("tables") or []
                data = tables[0].get("data") if tables else []
                rows = [row for row in (data or []) if _num(row[6]) > 0]
                if rows:
                    row = _pick_row(rows)
                    if row is not None:
                        return {
                            "date": roc_to_iso(row[0]),
                            "open": _num(row[3]), "high": _num(row[4]), "low": _num(row[5]), "close": _num(row[6]),
                            "volume_shares": _num(row[1]) * 1000,  # 櫃買單位為「張」
                            "source": "TPEx"
                        }
        except Exception as e:
            logger.debug(f"TPEx 官方行情抓取失敗 {stock_id} ({qd}): {e}")

    logger.warning(f"無法取得 {stock_id} 交易所官方日成交資料，改用 yfinance")
    return None


def fetch_latest_trade_date(stock_id: str = "2301") -> Optional[str]:
    """以 MoneyDJ 1 日分點頁面的資料日期作為最新交易日 (YYYY-MM-DD)"""
    r = fetch_moneydj_get(f"/z/zc/zco/zco_{stock_id}_1.djhtm", timeout=15)
    if r is None:
        return None
    html = r.content.decode("big5", errors="ignore")
    return _extract_moneydj_trade_date(html)

def fetch_period_chip_data(stock_id: str, window: int) -> Optional[Dict[str, Any]]:
    """
    從公開端點採集指定股票與週期之券商分點買賣統計與加權成本 (VWAP)
    """
    code = PERIOD_CODE_MAP.get(window)
    if not code:
        logger.error(f"不支援的週期天數: {window} 日")
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    try:
        resp = fetch_moneydj_get(f"/z/zc/zco/zco_{stock_id}_{code}.djhtm", headers=headers, timeout=15)
        if not resp or resp.status_code != 200:
            logger.error(f"抓取 {stock_id} 【{window}日】 失敗")
            return None

        html = resp.content.decode("big5", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")

        # 1. 萃取資料基準日期
        trade_date = _extract_moneydj_trade_date(html)
        if not trade_date:
            logger.error(f"抓取 {stock_id} 【{window}日】 找不到資料日期，視為失敗 (避免寫入無日期資料)")
            return None

        # 2. 解析統計數據與分點名單
        rows = soup.find_all("tr")
        top_buyers: List[Dict[str, Any]] = []
        top_sellers: List[Dict[str, Any]] = []
        total_buy_shares = 0
        total_sell_shares = 0
        avg_buy_cost = 0.0
        avg_sell_cost = 0.0

        for row in rows:
            raw_cells = row.find_all(["td", "th"])
            tds = [td.get_text(strip=True) for td in raw_cells]
            if not tds:
                continue

            if "合計買超張數" in tds and len(tds) >= 4:
                total_buy_shares = int(_clean_number(tds[1]))
                total_sell_shares = int(_clean_number(tds[3]))
            elif "平均買超成本" in tds and len(tds) >= 4:
                avg_buy_cost = _clean_number(tds[1])
                avg_sell_cost = _clean_number(tds[3])

            if len(tds) == 10 and tds[0] not in ["買超券商", "合計買超張數", "平均買超成本"]:
                b_name = tds[0]
                if b_name:
                    bhid_b, bcode_b = _extract_broker_link_codes(raw_cells[0])
                    top_buyers.append({
                        "broker_name": b_name,
                        "bhid": bhid_b,
                        "b_code": bcode_b,
                        "buy_shares": int(_clean_number(tds[1])),
                        "sell_shares": int(_clean_number(tds[2])),
                        "net_shares": int(_clean_number(tds[3])),
                        "ratio": _clean_number(tds[4])
                    })
                s_name = tds[5]
                if s_name:
                    bhid_s, bcode_s = _extract_broker_link_codes(raw_cells[5])
                    top_sellers.append({
                        "broker_name": s_name,
                        "bhid": bhid_s,
                        "b_code": bcode_s,
                        "buy_shares": int(_clean_number(tds[6])),
                        "sell_shares": int(_clean_number(tds[7])),
                        "net_shares": int(_clean_number(tds[8])),
                        "ratio": _clean_number(tds[9])
                    })

        return {
            "stock_id": stock_id,
            "window": window,
            "trade_date": trade_date,
            "avg_buy_cost": avg_buy_cost,
            "avg_sell_cost": avg_sell_cost,
            "total_buy_shares": total_buy_shares,
            "total_sell_shares": total_sell_shares,
            "top_buyers": top_buyers,
            "top_sellers": top_sellers
        }

    except Exception as e:
        logger.exception(f"解析 {stock_id} 【{window}日】 時發生異常: {e}")
        return None


def _extract_broker_link_codes(cell) -> tuple:
    """從券商分點 <td> 內的 <a href='...'> 擷取 (bhid, b_code)"""
    if not cell:
        return "", ""
    a_tag = cell.find("a")
    if not a_tag or not a_tag.get("href"):
        return "", ""
    href = a_tag["href"]
    m_bhid = re.search(r"BHID=([^&]+)", href, re.I)
    m_b = re.search(r"[?&]b=([^&]+)", href, re.I)
    return (m_bhid.group(1) if m_bhid else ""), (m_b.group(1) if m_b else "")


def fetch_historical_range_brokers(stock_id: str, start_date: str, end_date: str) -> Dict[str, List[Dict[str, Any]]]:
    """
    查詢過去任意歷史日期區間 (start_date ~ end_date) 的買賣超前 15 名分點與代碼
    用於反查歷史每次波段高點 (Swing High) 是誰在賣頂、波段低點 (Swing Low) 是誰在抄底
    """
    headers = {"User-Agent": "Mozilla/5.0"}
    buyers: List[Dict[str, Any]] = []
    sellers: List[Dict[str, Any]] = []
    try:
        resp = fetch_moneydj_get(f"/z/zc/zco/zco.djhtm?a={stock_id}&e={start_date}&f={end_date}", headers=headers, timeout=12)
        if not resp or resp.status_code != 200:
            return {"top_buyers": buyers, "top_sellers": sellers}
        html = resp.content.decode("big5", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")
        for row in soup.find_all("tr"):
            raw_cells = row.find_all(["td", "th"])
            tds = [td.get_text(strip=True) for td in raw_cells]
            if len(tds) == 10 and tds[0] not in ["買超券商", "合計買超張數", "平均買超成本", ""]:
                b_name = tds[0]
                if b_name:
                    bhid_b, bcode_b = _extract_broker_link_codes(raw_cells[0])
                    buyers.append({
                        "broker_name": b_name,
                        "bhid": bhid_b,
                        "b_code": bcode_b,
                        "buy_shares": int(_clean_number(tds[1])),
                        "sell_shares": int(_clean_number(tds[2])),
                        "net_shares": int(_clean_number(tds[3])),
                        "ratio": _clean_number(tds[4]),
                    })
                s_name = tds[5]
                if s_name:
                    bhid_s, bcode_s = _extract_broker_link_codes(raw_cells[5])
                    sellers.append({
                        "broker_name": s_name,
                        "bhid": bhid_s,
                        "b_code": bcode_s,
                        "buy_shares": int(_clean_number(tds[6])),
                        "sell_shares": int(_clean_number(tds[7])),
                        "net_shares": int(_clean_number(tds[8])),
                        "ratio": _clean_number(tds[9]),
                    })
    except Exception as e:
        logger.warning(f"查詢 {stock_id} 歷史區間 ({start_date}~{end_date}) 分點異常: {e}")
    return {"top_buyers": buyers, "top_sellers": sellers}


def fetch_broker_daily_ledger(
    stock_id: str, bhid: str, b_code: str, start_date: str, end_date: str
) -> List[Dict[str, Any]]:
    """
    調閱單一分點於指定期間 (例如過去 1 年) 的逐日買賣超明細帳本 (zco0.djhtm)
    """
    if not bhid or not b_code:
        return []
    headers = {"User-Agent": "Mozilla/5.0"}
    trades: List[Dict[str, Any]] = []
    try:
        resp = fetch_moneydj_get(
            f"/z/zc/zco/zco0/zco0.djhtm?A={stock_id}&BHID={bhid}&b={b_code}&C=1&D={start_date}&E={end_date}&ver=V3",
            headers=headers,
            timeout=12,
        )
        if not resp or resp.status_code != 200:
            return trades
        html = resp.content.decode("big5", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")
        for tr in soup.find_all("tr"):
            tds = [td.get_text(strip=True) for td in tr.find_all("td")]
            if len(tds) == 5 and "/" in tds[0] and tds[0][0].isdigit():
                try:
                    dt_iso = roc_to_iso(tds[0])
                    b = int(_clean_number(tds[1]))
                    s = int(_clean_number(tds[2]))
                    net = int(_clean_number(tds[4]))
                    trades.append({"date": dt_iso, "buy": b, "sell": s, "net": net})
                except Exception:
                    continue
    except Exception as e:
        logger.warning(f"調閱 {stock_id} 分點 ({bhid}/{b_code}) 逐日帳本異常: {e}")
    return trades


def _calc_streak(values: List[int]) -> int:
    """計算最新日起的連買(>0)或連賣(<0)天數，買為正數、賣為負數"""
    if not values or values[0] == 0:
        return 0
    sign = 1 if values[0] > 0 else -1
    streak = 0
    for v in values:
        if (sign > 0 and v > 0) or (sign < 0 and v < 0):
            streak += 1
        else:
            break
    return streak * sign


def fetch_institutional_investors(stock_id: str) -> Optional[Dict[str, Any]]:
    """抓取最新三大法人買賣超動態，並解析近 20 日連買賣天數與 5D/20D 累計"""
    try:
        r = fetch_moneydj_get(f"/z/zc/zcl/zcl.djhtm?a={stock_id}", timeout=15)
        if not r or r.status_code != 200:
            return None
        r.encoding = "big5"
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.find_all("tr")
        found_header = False
        daily_records: List[Dict[str, Any]] = []
        for row in rows:
            tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
            if len(tds) >= 11 and tds[0] == "日期" and "外資" in tds[1]:
                found_header = True
                continue
            if found_header and len(tds) >= 11:
                iso_d = roc_to_iso(tds[0])
                if not iso_d:
                    continue
                daily_records.append({
                    "date": tds[0],
                    "iso_date": iso_d,
                    "foreign_buy_net": int(_clean_number(tds[1])),
                    "investment_trust_net": int(_clean_number(tds[2])),
                    "dealer_net": int(_clean_number(tds[3])),
                    "institutional_total_net": int(_clean_number(tds[4])),
                    "foreign_ratio": _clean_number(tds[9]),
                    "institutional_ratio": _clean_number(tds[10]),
                })
                if len(daily_records) >= 20:
                    break
        if not daily_records:
            return None
        latest = dict(daily_records[0])
        f_list = [x["foreign_buy_net"] for x in daily_records]
        t_list = [x["investment_trust_net"] for x in daily_records]
        tot_list = [x["institutional_total_net"] for x in daily_records]
        latest.update({
            "foreign_streak": _calc_streak(f_list),
            "trust_streak": _calc_streak(t_list),
            "foreign_5d": sum(f_list[:5]),
            "trust_5d": sum(t_list[:5]),
            "total_5d": sum(tot_list[:5]),
            "foreign_20d": sum(f_list),
            "trust_20d": sum(t_list),
            "total_20d": sum(tot_list),
        })
        return latest
    except Exception as e:
        logger.error(f"抓取 {stock_id} 三大法人資料異常: {e}")
    return None


def fetch_margin_trading(stock_id: str) -> Optional[Dict[str, Any]]:
    """抓取最新融資融券動態（含近5日現券償還 / 券買統計供 CB 套利檢測）"""
    try:
        r = fetch_moneydj_get(f"/z/zc/zcn/zcn.djhtm?a={stock_id}", timeout=15)
        if not r or r.status_code != 200:
            return None
        r.encoding = "big5"
        soup = BeautifulSoup(r.text, "html.parser")
        rows = soup.find_all("tr")
        found_header = False
        rows_5 = []
        for row in rows:
            tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
            if len(tds) >= 15 and tds[0] == "日期" and "買進" in tds[1]:
                found_header = True
                continue
            if found_header and len(tds) >= 15:
                rows_5.append(tds)
                if len(rows_5) >= 5:
                    break
        if rows_5:
            latest = rows_5[0]
            return {
                "date": latest[0],
                "iso_date": roc_to_iso(latest[0]),
                "margin_balance": int(_clean_number(latest[4])),
                "margin_diff": int(_clean_number(latest[5])),
                "margin_diff_5d": sum(int(_clean_number(r[5])) for r in rows_5),
                "short_balance": int(_clean_number(latest[11])),
                "short_diff": int(_clean_number(latest[12])),
                "short_diff_5d": sum(int(_clean_number(r[12])) for r in rows_5),
                "short_margin_ratio": _clean_number(latest[13]),
                "short_buy_today": int(_clean_number(latest[9])),
                "short_repay_today": int(_clean_number(latest[10])),
                "short_buy_5d": sum(int(_clean_number(r[9])) for r in rows_5),
                "short_repay_5d": sum(int(_clean_number(r[10])) for r in rows_5),
            }
    except Exception as e:
        logger.error(f"抓取 {stock_id} 融資融券資料異常: {e}")
    return None


def classify_margin_5d_signal(
    margin_data: Optional[Dict[str, Any]],
    has_cb: bool = False,
) -> Dict[str, Any]:
    """
    共用 5D 融資融券與券資比訊號分類器（供策略二、策略三共用 Single Source of Truth）：
    - 無 CB 但 5D 融資大減 (<= -500) 且融券暴增 (>= +1,000) 且券資比 >= 15%：
      ⚠️現增/套利鎖價(非真軋空)（-6.0，絕不誤標 ✨5D資減 或 🔥高券資比）
    - 5D 融資淨減 (< 0)：✨5D資減（籌碼沉澱，+4.0）
    - 5D 融資激增 (>= 500 張或佔比 >= 15% 且 >= 150 張)：⚠️5D資增過熱（-5.0）
    - 券資比 >= 15%：🔥高券資比(xx.x%)
    """
    if not margin_data:
        return {
            "available": False,
            "date": "",
            "margin_diff": 0,
            "margin_diff_5d": 0,
            "margin_balance": 0,
            "short_diff_5d": 0,
            "short_margin_ratio": 0.0,
            "is_spo_arb": False,
            "tags": [],
            "tone": "unknown",
            "score_delta": 0.0,
            "compact_text": "",
        }
    m_diff = int(margin_data.get("margin_diff") or 0)
    m_5d = int(margin_data.get("margin_diff_5d", m_diff) or 0)
    m_bal = int(margin_data.get("margin_balance") or 0)
    s_5d = int(margin_data.get("short_diff_5d", margin_data.get("short_diff") or 0) or 0)
    sm_ratio = float(margin_data.get("short_margin_ratio") or 0.0)
    m_date = str(margin_data.get("iso_date") or margin_data.get("date") or "")

    if not has_cb and m_5d <= -500 and s_5d >= 1000 and sm_ratio >= 15.0:
        return {
            "available": True,
            "date": m_date,
            "margin_diff": m_diff,
            "margin_diff_5d": m_5d,
            "margin_balance": m_bal,
            "short_diff_5d": s_5d,
            "short_margin_ratio": sm_ratio,
            "is_spo_arb": True,
            "tags": [f"⚠️現增/套利鎖價(券資比{sm_ratio:.1f}%・非真軋空)"],
            "tone": "warn",
            "score_delta": -6.0,
            "compact_text": f"⚠️現增/套利鎖價｜資5D {m_5d:+,}張・券5D {s_5d:+,}張｜券資比{sm_ratio:.1f}%",
        }

    tags: List[str] = []
    if m_5d < 0:
        tags.append("✨5D資減")
        tone = "bull"
        score_delta = 4.0
    elif m_5d >= 500 or (m_bal > 0 and m_5d >= 150 and (m_5d / m_bal) >= 0.15):
        tags.append("⚠️5D資增過熱")
        tone = "warn"
        score_delta = -5.0
    else:
        tone = "neutral"
        score_delta = 0.0

    if sm_ratio >= 15.0:
        tags.append(f"🔥高券資比({sm_ratio:.1f}%)")

    compact_text = f"資5D {m_5d:+,}張(當日{m_diff:+,})｜券資比{sm_ratio:.1f}%"
    return {
        "available": True,
        "date": m_date,
        "margin_diff": m_diff,
        "margin_diff_5d": m_5d,
        "margin_balance": m_bal,
        "short_diff_5d": s_5d,
        "short_margin_ratio": sm_ratio,
        "is_spo_arb": False,
        "tags": tags,
        "tone": tone,
        "score_delta": score_delta,
        "compact_text": compact_text,
    }


_SBL_CACHE: Dict[str, Dict[str, Any]] = {}


def _fetch_sbl_daily_tables(date_yyyymmdd: str) -> Optional[Dict[str, Any]]:
    """依日期快取抓取證交所 TWT72U (借券餘額)、TWT93U (上市借券賣出) 與櫃買中心 SBL (上櫃借券賣出)"""
    if date_yyyymmdd in _SBL_CACHE:
        return _SBL_CACHE[date_yyyymmdd]

    from datetime import datetime as _dt
    try:
        dt_obj = _dt.strptime(date_yyyymmdd, "%Y%m%d")
    except Exception:
        return None

    borrow_map: Dict[str, Dict[str, int]] = {}
    sell_map: Dict[str, Dict[str, int]] = {}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    # 1. TWSE TWT72U: 借券餘額 (涵蓋上市與上櫃)
    try:
        r72 = _safe_get(
            f"https://www.twse.com.tw/rwd/zh/lending/TWT72U?response=json&date={date_yyyymmdd}",
            headers=headers, timeout=12, retries=1
        )
        if r72 and r72.status_code == 200:
            j72 = r72.json()
            if j72.get("stat") == "OK":
                for row in j72.get("data", []):
                    if len(row) >= 6:
                        sid = str(row[0]).strip()
                        prev_b = round(_clean_number(row[2]) / 1000)
                        b_today = round(_clean_number(row[3]) / 1000)
                        r_today = round(_clean_number(row[4]) / 1000)
                        bal = round(_clean_number(row[5]) / 1000)
                        borrow_map[sid] = {
                            "sbl_borrow_prev": prev_b,
                            "sbl_borrow_today": b_today,
                            "sbl_borrow_return": r_today,
                            "sbl_borrow_balance": bal,
                            "sbl_borrow_diff": bal - prev_b,
                        }
    except Exception as e:
        logger.debug(f"TWT72U ({date_yyyymmdd}) 讀取失敗: {e}")

    # 2. TWSE TWT93U: 上市借券賣出明細
    try:
        r93 = _safe_get(
            f"https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?response=json&date={date_yyyymmdd}",
            headers=headers, timeout=18, retries=2
        )
        if r93 and r93.status_code == 200:
            j93 = r93.json()
            if j93.get("stat") == "OK":
                for row in j93.get("data", []):
                    if len(row) >= 13:
                        sid = str(row[0]).strip()
                        prev_s = round(_clean_number(row[8]) / 1000)
                        s_today = round(_clean_number(row[9]) / 1000)
                        s_ret = round(_clean_number(row[10]) / 1000)
                        s_bal = round(_clean_number(row[12]) / 1000)
                        sell_map[sid] = {
                            "sbl_sell_prev": prev_s,
                            "sbl_sell_today": s_today,
                            "sbl_sell_return": s_ret,
                            "sbl_sell_balance": s_bal,
                            "sbl_sell_diff": s_bal - prev_s,
                        }
    except Exception as e:
        logger.debug(f"TWT93U ({date_yyyymmdd}) 讀取失敗: {e}")

    # 3. TPEx SBL: 上櫃借券賣出明細
    try:
        tpex_date = dt_obj.strftime("%Y/%m/%d")
        rtp = _safe_get(
            f"https://www.tpex.org.tw/www/zh-tw/margin/sbl?date={tpex_date}&response=json",
            headers=headers, timeout=12, retries=1
        )
        if rtp and rtp.status_code == 200:
            jtp = rtp.json()
            tables = jtp.get("tables", [])
            if tables and tables[0].get("data"):
                for row in tables[0]["data"]:
                    if len(row) >= 13:
                        sid = str(row[0]).strip()
                        prev_s = round(_clean_number(row[8]) / 1000)
                        s_today = round(_clean_number(row[9]) / 1000)
                        s_ret = round(_clean_number(row[10]) / 1000)
                        s_bal = round(_clean_number(row[12]) / 1000)
                        sell_map[sid] = {
                            "sbl_sell_prev": prev_s,
                            "sbl_sell_today": s_today,
                            "sbl_sell_return": s_ret,
                            "sbl_sell_balance": s_bal,
                            "sbl_sell_diff": s_bal - prev_s,
                        }
    except Exception as e:
        logger.debug(f"TPEx SBL ({date_yyyymmdd}) 讀取失敗: {e}")

    if not borrow_map and not sell_map:
        return None

    iso_date = dt_obj.strftime("%Y-%m-%d")
    res = {"iso_date": iso_date, "borrow": borrow_map, "sell": sell_map}
    _SBL_CACHE[date_yyyymmdd] = res
    return res


def fetch_sbl_trading(stock_id: str, trade_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """抓取個股最新借券餘額與借券賣出動態 (自動從目標日回溯最多 5 天以應對盤後尚未公布)"""
    from datetime import datetime as _dt, timedelta as _td

    if trade_date:
        clean_date = trade_date.replace("-", "")
        try:
            base_dt = _dt.strptime(clean_date, "%Y%m%d")
        except Exception:
            base_dt = _dt.now(_TW_TZ).replace(tzinfo=None)
    else:
        base_dt = _dt.now(_TW_TZ).replace(tzinfo=None)

    best_b_info: Dict[str, int] = {}
    best_s_info: Dict[str, int] = {}
    best_date = ""

    for offset in range(6):
        check_dt = base_dt - _td(days=offset)
        if check_dt.weekday() >= 5:
            continue
        ymd = check_dt.strftime("%Y%m%d")
        tables = _fetch_sbl_daily_tables(ymd)
        if not tables:
            continue

        b_info = tables["borrow"].get(stock_id, {})
        s_info = tables["sell"].get(stock_id, {})
        if not best_b_info and b_info:
            best_b_info = b_info
            best_date = best_date or tables["iso_date"]
        if not best_s_info and s_info:
            best_s_info = s_info
            best_date = best_date or tables["iso_date"]
        if best_b_info and best_s_info:
            break

    if not best_s_info:
        # 備援：GitHub Actions 海外 IP 若無法解析 www.twse.com.tw，改由 FinMind 免費 API 取得借券賣出餘額
        try:
            start_s = (base_dt - _td(days=7)).strftime("%Y-%m-%d")
            fm_r = _safe_get(
                f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanDailyShortSaleBalances&data_id={stock_id}&start_date={start_s}",
                timeout=12, retries=1
            )
            if fm_r and fm_r.status_code == 200:
                fm_data = fm_r.json().get("data", [])
                if fm_data:
                    latest_fm = fm_data[-1]
                    prev_s = round(_clean_number(str(latest_fm.get("SBLShortSalesPreviousDayBalance", 0))) / 1000)
                    s_today = round(_clean_number(str(latest_fm.get("SBLShortSalesShortSales", 0))) / 1000)
                    s_ret = round(_clean_number(str(latest_fm.get("SBLShortSalesReturns", 0))) / 1000)
                    s_bal = round(_clean_number(str(latest_fm.get("SBLShortSalesCurrentDayBalance", 0))) / 1000)
                    best_s_info = {
                        "sbl_sell_prev": prev_s,
                        "sbl_sell_today": s_today,
                        "sbl_sell_return": s_ret,
                        "sbl_sell_balance": s_bal,
                        "sbl_sell_diff": s_bal - prev_s,
                    }
                    best_date = best_date or str(latest_fm.get("date", ""))
        except Exception as e:
            logger.debug(f"FinMind SBL fallback ({stock_id}) 失敗: {e}")

    if not best_b_info and not best_s_info:
        return None

    return {
        "iso_date": best_date,
        "sbl_borrow_prev": best_b_info.get("sbl_borrow_prev", 0),
        "sbl_borrow_today": best_b_info.get("sbl_borrow_today", 0),
        "sbl_borrow_return": best_b_info.get("sbl_borrow_return", 0),
        "sbl_borrow_balance": best_b_info.get("sbl_borrow_balance", 0),
        "sbl_borrow_diff": best_b_info.get("sbl_borrow_diff", 0),
        "sbl_sell_prev": best_s_info.get("sbl_sell_prev", 0),
        "sbl_sell_today": best_s_info.get("sbl_sell_today", 0),
        "sbl_sell_return": best_s_info.get("sbl_sell_return", 0),
        "sbl_sell_balance": best_s_info.get("sbl_sell_balance", 0),
        "sbl_sell_diff": best_s_info.get("sbl_sell_diff", 0),
    }


_SBL_DEALS_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _parse_roc_date_to_iso(roc_str: str) -> str:
    """將民國日期字串（如 '115年12月28日'）轉為 ISO 格式 '2026-12-28'。"""
    if not roc_str:
        return ""
    m = re.search(r"(\d{2,3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", str(roc_str))
    if not m:
        return ""
    try:
        year = int(m.group(1)) + 1911
        month = int(m.group(2))
        day = int(m.group(3))
        return f"{year:04d}-{month:02d}-{day:02d}"
    except Exception:
        return ""


def fetch_sbl_deal_details(
    stock_id: str,
    target_date: Optional[str] = None,
    lookback_days: int = 14,
) -> Dict[str, Any]:
    """抓取證交所 t13sa710 歷史借券成交明細（注意：row[3] 單位已為「張」，切勿再除以 1000）。"""
    sid = str(stock_id).strip()
    if target_date:
        clean = str(target_date).replace("-", "").strip()
        try:
            end_dt = datetime.strptime(clean, "%Y%m%d")
        except Exception:
            end_dt = datetime.now(_TW_TZ).replace(tzinfo=None)
    else:
        end_dt = datetime.now(_TW_TZ).replace(tzinfo=None)

    target_iso = end_dt.strftime("%Y-%m-%d")
    cache_key = (sid, target_iso)
    if cache_key in _SBL_DEALS_CACHE:
        return _SBL_DEALS_CACHE[cache_key]

    end_ymd = end_dt.strftime("%Y%m%d")
    start_ymd = (end_dt - timedelta(days=max(1, int(lookback_days)))).strftime("%Y%m%d")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    endpoints = [
        f"https://www.twse.com.tw/SBL/t13sa710?response=json&startDate={start_ymd}&endDate={end_ymd}&stockNo={sid}",
        f"https://www.twse.com.tw/rwd/zh/lending/t13sa710?response=json&startDate={start_ymd}&endDate={end_ymd}&stockNo={sid}",
    ]

    last_err = ""
    raw_rows: Optional[List[Any]] = None
    api_ok = False
    for url in endpoints:
        try:
            resp = _safe_get(url, headers=headers, timeout=10, retries=1)
            if resp and resp.status_code == 200:
                payload = resp.json()
                stat = str(payload.get("stat") or "")
                if stat == "OK":
                    raw_rows = payload.get("data") or []
                    api_ok = True
                    break
                if "沒有符合條件" in stat or "查無" in stat:
                    raw_rows = []
                    api_ok = True
                    break
                last_err = f"TWSE stat={stat}"
            else:
                sc = resp.status_code if resp is not None else "no_response"
                last_err = f"HTTP {sc}"
        except Exception as e:
            last_err = str(e)[:120]
            logger.debug(f"t13sa710 ({sid}, {target_iso}) 端點失敗: {e}")

    if not api_ok or raw_rows is None:
        result = {
            "available": False,
            "api_ok": False,
            "target_date": target_iso,
            "deals_on_date": [],
            "recent_deals": [],
            "error": last_err or "t13sa710 連線或解析失敗",
        }
        _SBL_DEALS_CACHE[cache_key] = result
        return result

    deals_on_date: List[Dict[str, Any]] = []
    recent_deals: List[Dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, (list, tuple)) or len(row) < 8:
            continue
        t_iso = _parse_roc_date_to_iso(str(row[0]))
        lots = int(round(_clean_number(str(row[3]))))
        if lots <= 0 or not t_iso:
            continue
        rec = {
            "trade_date": t_iso,
            "deal_type": str(row[2]).strip(),
            "lots": lots,  # 單位：張 (t13sa710 原始回傳即為交易單位)
            "fee_rate_pct": float(_clean_number(str(row[4]))),
            "close_price": float(_clean_number(str(row[5]))),
            "due_date_roc": str(row[6]).strip(),
            "term_days": int(round(_clean_number(str(row[7])))),
        }
        if t_iso == target_iso:
            deals_on_date.append(rec)
        else:
            recent_deals.append(rec)

    deals_on_date.sort(key=lambda d: d["lots"], reverse=True)
    recent_deals.sort(key=lambda d: (d["trade_date"], d["lots"]), reverse=True)

    result = {
        "available": bool(deals_on_date),
        "api_ok": True,
        "target_date": target_iso,
        "deals_on_date": deals_on_date,
        "recent_deals": recent_deals,
        "error": "" if deals_on_date else "當日無 t13sa710 成交明細（可能為上櫃股、券商雙向借券內轉或僅還券異動）",
    }
    _SBL_DEALS_CACHE[cache_key] = result
    return result


_DAY_TRADE_CACHE: Dict[str, Dict[str, Any]] = {}


def fetch_day_trading_ratio(stock_id: str, trade_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """抓取證交所 TWTB4U 個股當日沖銷成交股數與比重 (自動回溯至最近已公布交易日)"""
    from datetime import datetime as _dt, timedelta as _td

    if trade_date:
        try:
            base_dt = _dt.strptime(trade_date.replace("-", ""), "%Y%m%d")
        except Exception:
            base_dt = _dt.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
    else:
        base_dt = _dt.now(timezone(timedelta(hours=8))).replace(tzinfo=None)

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    for offset in range(6):
        check_dt = base_dt - _td(days=offset)
        if check_dt.weekday() >= 5:
            continue
        ymd = check_dt.strftime("%Y%m%d")
        if ymd not in _DAY_TRADE_CACHE:
            day_map: Dict[str, int] = {}
            # 1) TWSE 上市 TWTB4U
            try:
                r = _safe_get(
                    f"https://www.twse.com.tw/exchangeReport/TWTB4U?response=json&date={ymd}",
                    headers=headers, timeout=12, retries=1
                )
                if r and r.status_code == 200:
                    j = r.json()
                    if j.get("stat") == "OK":
                        for t in j.get("tables", []):
                            rows = t.get("data", [])
                            if len(rows) > 5:
                                for row in rows:
                                    if len(row) >= 4:
                                        sid = str(row[0]).strip()
                                        day_map[sid] = round(_clean_number(row[3]) / 1000)
            except Exception as e:
                logger.debug(f"TWTB4U ({ymd}) 讀取失敗: {e}")
            # 2) TPEx 上櫃 intraday/stat (補齊上櫃當沖量，避免 3293/3491 失真成 0%)
            try:
                tp_r = requests.post(
                    "https://www.tpex.org.tw/www/zh-tw/intraday/stat",
                    data={"type": "Daily", "date": check_dt.strftime("%Y/%m/%d"), "response": "json"},
                    headers=headers,
                    timeout=10,
                )
                if tp_r.status_code == 200:
                    tp_j = tp_r.json()
                    tables = tp_j.get("tables", [])
                    if len(tables) >= 2:
                        for row in tables[1].get("data", []):
                            if len(row) >= 4:
                                sid = str(row[0]).strip()
                                if sid and sid not in day_map:
                                    day_map[sid] = round(_clean_number(str(row[3])) / 1000)
            except Exception as e:
                logger.debug(f"TPEx intraday/stat ({ymd}) 讀取失敗: {e}")
            # 僅在取得有效資料時寫入快取，避免暫時性逾時毒化整個程序
            if day_map:
                _DAY_TRADE_CACHE[ymd] = {"iso_date": check_dt.strftime("%Y-%m-%d"), "data": day_map}

        cached = _DAY_TRADE_CACHE.get(ymd) or {}
        if cached and stock_id in cached.get("data", {}):
            return {
                "iso_date": cached["iso_date"],
                "day_trade_lots": cached["data"][stock_id],
            }

    # 備援：若 TWSE/TPEx 官方源連線受限，改由 FinMind（嚴格限定 end_date 並排除 Volume=0 占位列）
    try:
        start_s = (base_dt - _td(days=7)).strftime("%Y-%m-%d")
        end_s = base_dt.strftime("%Y-%m-%d")
        fm_r = _safe_get(
            f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockDayTrading&data_id={stock_id}&start_date={start_s}&end_date={end_s}",
            timeout=12, retries=1
        )
        if fm_r and fm_r.status_code == 200:
            fm_data = [
                row for row in (fm_r.json().get("data", []) or [])
                if str(row.get("date", "")) <= end_s and _clean_number(str(row.get("Volume", 0))) > 0
            ]
            if fm_data:
                latest_fm = fm_data[-1]
                return {
                    "iso_date": str(latest_fm.get("date", "")),
                    "day_trade_lots": round(_clean_number(str(latest_fm.get("Volume", 0))) / 1000),
                }
    except Exception as e:
        logger.debug(f"FinMind DayTrade fallback ({stock_id}) 失敗: {e}")
    return None


def fetch_monthly_revenue(stock_id: str) -> Optional[Dict[str, Any]]:
    """抓取個股最新月營收、月增率 (MoM)、年增率 (YoY) 與累計營收年增率"""
    try:
        r = fetch_moneydj_get(f"/z/zc/zch/zch.djhtm?a={stock_id}", timeout=12)
        if not r or r.status_code != 200:
            return None
        r.encoding = "big5"
        soup = BeautifulSoup(r.text, "html.parser")
        found_header = False
        for tr in soup.find_all("tr"):
            tds = [td.get_text(strip=True) for td in tr.find_all(["td", "th"])]
            if len(tds) >= 7 and tds[0] == "年/月" and "營收" in tds[1]:
                found_header = True
                continue
            if found_header and len(tds) >= 7 and "/" in tds[0]:
                return {
                    "rev_month": tds[0],
                    "rev_amount_k": int(_clean_number(tds[1])),
                    "rev_mom": _clean_number(tds[2]),
                    "rev_yoy": _clean_number(tds[4]),
                    "cum_rev_yoy": _clean_number(tds[6]),
                }
    except Exception as e:
        logger.debug(f"抓取 {stock_id} 月營收異常: {e}")
    return None


def _fetch_dispersion_norway(stock_id: str) -> Optional[Dict[str, Any]]:
    """
    從台灣股市資訊網解析完整集保股權分散歷程 (近 26 週):
    - >200張主力大戶持股比例、人數、週增減、人均持股張數
    - <10張純散戶持股比例、人數、週增減、人均持股張數
    - 6 個月歷史趨勢圖序列 (dates, over_200_pct, under_10_pct, prices)
    """
    url = f"https://norway.twsthr.info/StockHolders.aspx?stock={stock_id}"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        r = _safe_get(url, headers=headers, timeout=12, retries=2)
        if not r or r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")
        tables = soup.find_all("table")

        detail_table = None
        price_table = None
        count_table = None

        for t in tables:
            txt = t.get_text()
            if "小於1張" in txt and "1000張以上" in txt:
                detail_table = t
            elif ">400張大股東持有張數" in txt and "收盤價" in txt:
                price_table = t
            elif "持股張數分級" in txt and "400 張以上" in txt:
                count_table = t

        if not detail_table or not price_table:
            return None

        price_map = {}
        for row in price_table.find_all("tr"):
            tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
            for i, val in enumerate(tds):
                if re.match(r"^\d{8}$", val):
                    sub = tds[i:]
                    if len(sub) >= 13:
                        d_str = f"{val[:4]}-{val[4:6]}-{val[6:8]}"
                        try:
                            tot_s = float(sub[1].replace(",", ""))
                            tot_h = int(sub[2].replace(",", ""))
                            o400_pct = float(sub[5].replace(",", ""))
                            o400_h = int(sub[6].replace(",", ""))
                            p_val = float(sub[12].replace(",", ""))
                            price_map[d_str] = {
                                "price": p_val,
                                "total_holders": tot_h,
                                "over_400_pct": o400_pct,
                                "over_400_cnt": o400_h,
                                "total_shares": tot_s,
                                "major_1000_pct": float(sub[11].replace(",", ""))
                            }
                        except Exception:
                            pass

        # 解析 count_table (D2) 近期週次精確人數
        exact_counts = {}
        if count_table:
            dates_row = None
            rows = count_table.find_all("tr")
            for r in rows:
                c_dates = [td.get_text(strip=True) for td in r.find_all(["td", "th"]) if re.match(r"^\d{8}$", td.get_text(strip=True))]
                if c_dates:
                    dates_row = c_dates
                    break
            if dates_row:
                for d in dates_row:
                    iso_d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                    exact_counts[iso_d] = {"u10": 0, "o200": 0}

                for row in rows:
                    tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
                    lbl = tds[1] if len(tds) > 1 else ""
                    for i, d in enumerate(dates_row):
                        iso_d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
                        col_idx = 2 + i * 4
                        if len(tds) > col_idx:
                            try:
                                c = int(tds[col_idx].replace(",", ""))
                                if lbl in ["1-999股", "1-5張", "5-10張"]:
                                    exact_counts[iso_d]["u10"] += c
                                elif lbl in ["200-400張", "400-600張", "600-800張", "800-1,000張", "1,000張以上"]:
                                    exact_counts[iso_d]["o200"] += c
                            except Exception:
                                pass

        # Pass 1: 收集近期 26 週原始比率資料，並從精確週次 (count_table) 校準估算錨點，避免第 3↔4 週人為斷崖
        parsed_rows = []
        seen_dates = set()
        for row in detail_table.find_all("tr"):
            tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
            for c_idx, val in enumerate(tds):
                if re.match(r"^\d{8}$", val):
                    d_str = f"{val[:4]}-{val[4:6]}-{val[6:8]}"
                    if d_str in seen_dates:
                        continue
                    sub_vals = tds[c_idx+1:c_idx+16]
                    if len(sub_vals) >= 15:
                        try:
                            floats = [float(v.replace(",", "")) for v in sub_vals]
                            u10 = round(sum(floats[0:3]), 2)
                            p_200_400 = floats[10]
                            o200 = round(sum(floats[10:15]), 2)
                            o1000 = round(floats[14], 2)
                            p_info = price_map.get(d_str, {})
                            parsed_rows.append((d_str, u10, p_200_400, o200, o1000, floats[:15], p_info))
                            seen_dates.add(d_str)
                        except Exception:
                            pass

        if not parsed_rows:
            return None

        parsed_rows = parsed_rows[:26]

        # 從精確週次建立校準錨點（最舊精確週作為散戶占比銜接點、200-400張均張中位數作為大戶人數銜接）
        exact_boundary_rows = []
        avg_200_400_samples = []
        for d_str, u10, p_200_400, o200, o1000, floats, p_info in parsed_rows:
            ec = exact_counts.get(d_str)
            if not ec or ec.get("o200", 0) <= 0 or ec.get("u10", 0) <= 0:
                continue
            tot_s = p_info.get("total_shares", 0)
            tot_h = p_info.get("total_holders", 0)
            o400_cnt = p_info.get("over_400_cnt", 0)
            if tot_h > 0:
                exact_boundary_rows.append((d_str, ec["u10"] / tot_h, u10))
            diff_cnt = ec["o200"] - o400_cnt
            if diff_cnt > 0 and tot_s > 0 and p_200_400 > 0:
                avg_200_400_samples.append((tot_s * (p_200_400 / 100.0)) / diff_cnt)

        anchor_u10_share = None
        anchor_u10_pct = 0.0
        if exact_boundary_rows:
            # 取最舊的精確週次作為過渡到推估週次的基準點
            _, raw_share, anchor_u10_pct = exact_boundary_rows[-1]
            anchor_u10_share = min(0.99, max(0.45, raw_share))

        if avg_200_400_samples:
            s_sorted = sorted(avg_200_400_samples)
            mid = len(s_sorted) // 2
            med_avg = s_sorted[mid] if len(s_sorted) % 2 == 1 else (s_sorted[mid - 1] + s_sorted[mid]) / 2.0
            anchor_200_400_avg_lots = min(400.0, max(200.0, med_avg))
        else:
            anchor_200_400_avg_lots = 280.0

        # Pass 2: 產出最終 26 週序列，並標註 count_is_estimated
        history_weeks = []
        for d_str, u10, p_200_400, o200, o1000, floats, p_info in parsed_rows:
            tot_s = p_info.get("total_shares", 0)
            tot_h = p_info.get("total_holders", 0)
            o400_cnt = p_info.get("over_400_cnt", 0)

            if d_str in exact_counts and exact_counts[d_str]["o200"] > 0:
                o200_cnt = exact_counts[d_str]["o200"]
                u10_cnt = exact_counts[d_str]["u10"]
                count_is_estimated = False
            else:
                cnt_200_400 = round((tot_s * (p_200_400 / 100.0)) / anchor_200_400_avg_lots) if tot_s > 0 else 0
                o200_cnt = o400_cnt + cnt_200_400
                if anchor_u10_share is not None:
                    est_share = min(0.99, max(0.45, anchor_u10_share + (u10 - anchor_u10_pct) / 100.0 * 0.07))
                    u10_cnt = round(tot_h * est_share) if tot_h > 0 else 0
                else:
                    u10_cnt = round(tot_h * (0.925 + (u10 / 100.0) * 0.07)) if tot_h > 0 else 0
                count_is_estimated = True

            history_weeks.append({
                "date": d_str,
                "under_10_pct": u10,
                "over_200_pct": o200,
                "over_1000_pct": o1000,
                "price": p_info.get("price", 0.0),
                "total_holders": tot_h,
                "over_400_cnt": o400_cnt,
                "over_200_cnt": o200_cnt,
                "under_10_cnt": u10_cnt,
                "count_is_estimated": count_is_estimated,
                "tiers_pct": floats,
            })

        history_asc = list(reversed(history_weeks))

        latest_w = history_weeks[0]
        prev_w = history_weeks[1] if len(history_weeks) > 1 else latest_w

        o200_count_latest = latest_w.get("over_200_cnt", 0)
        o200_count_prev = prev_w.get("over_200_cnt", 0)
        u10_count_latest = latest_w.get("under_10_cnt", 0)
        u10_count_prev = prev_w.get("under_10_cnt", 0)

        latest_w = history_weeks[0]
        prev_w = history_weeks[1] if len(history_weeks) > 1 else latest_w

        o200_ratio = latest_w.get("over_200_pct", 0.0)
        o200_diff = round(o200_ratio - prev_w.get("over_200_pct", 0.0), 2)
        u10_ratio = latest_w.get("under_10_pct", 0.0)
        u10_diff = round(u10_ratio - prev_w.get("under_10_pct", 0.0), 2)

        tot_shares = price_map.get(latest_w.get("date"), {}).get("total_shares", 0)
        o200_shares = tot_shares * (o200_ratio / 100.0)
        u10_shares = tot_shares * (u10_ratio / 100.0)

        avg_shares_o200 = round(o200_shares / o200_count_latest, 1) if o200_count_latest > 0 else 0.0
        avg_shares_u10 = round(u10_shares / u10_count_latest, 2) if u10_count_latest > 0 else 0.0

        dates_52w = sorted(price_map.keys(), reverse=True)[:52]
        dates_52w.reverse()
        trend_chart_52w = {
            "dates": dates_52w,
            "over_400_pct": [price_map[d].get("over_400_pct", 0.0) for d in dates_52w],
            "over_1000_pct": [price_map[d].get("major_1000_pct", 0.0) for d in dates_52w],
            "total_holders": [price_map[d].get("total_holders", 0) for d in dates_52w],
            "over_400_cnt": [price_map[d].get("over_400_cnt", 0) for d in dates_52w],
            "prices": [price_map[d].get("price", 0.0) for d in dates_52w],
        }

        return {
            "date": latest_w.get("date", ""),
            "over_200_ratio": o200_ratio,
            "over_200_diff": o200_diff,
            "over_200_count": o200_count_latest,
            "over_200_count_diff": o200_count_latest - o200_count_prev,
            "avg_shares_over_200": avg_shares_o200,

            "under_10_ratio": u10_ratio,
            "under_10_diff": u10_diff,
            "under_10_count": u10_count_latest,
            "under_10_count_diff": u10_count_latest - u10_count_prev,
            "avg_shares_under_10": avg_shares_u10,

            # 向下相容既有欄位
            "concentration_ratio": o200_ratio,
            "concentration_diff": o200_diff,
            "major_holder_ratio": latest_w.get("over_1000_pct", 0.0),

            # 6 個月趨勢圖數據序列 (升冪排序)
            "trend_chart": {
                "dates": [w["date"] for w in history_asc],
                "over_200_pct": [w["over_200_pct"] for w in history_asc],
                "under_10_pct": [w["under_10_pct"] for w in history_asc],
                "prices": [w["price"] for w in history_asc],
                "over_200_cnt": [w["over_200_cnt"] for w in history_asc],
                "under_10_cnt": [w["under_10_cnt"] for w in history_asc],
                "tiers_pct": [w.get("tiers_pct", []) for w in history_asc],
                "total_holders": [w.get("total_holders", 0) for w in history_asc],
                "over_400_cnt": [w.get("over_400_cnt", 0) for w in history_asc],
                "count_is_estimated": [bool(w.get("count_is_estimated", True)) for w in history_asc],
            },
            # 52 週全景真實數據序列 (>400張% × 總股東人數 × 週收盤價，零額外 HTTP 請求)
            "trend_chart_52w": trend_chart_52w,
        }
    except Exception as e:
        logger.warning(f"解析 {stock_id} 完整集保歷程失敗: {e}，將嘗試 fallback 至 HiStock")
        return None


def fetch_shareholding_dispersion(
    stock_id: str,
    db: Any = None,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    抓取集保股權分散表 (優先解析 6 個月 >200張大戶 ✕ <10張散戶歷程，失敗則自動降級至 HiStock)
    支援週快取機制：在週五 20:30 官方換週前，自動命中 SQLite 快取秒讀 (0 外部網路請求)
    """
    if db is not None and not force_refresh:
        try:
            is_valid, cached = db.is_dispersion_cache_valid(stock_id)
            if is_valid and cached and cached.get("trend_chart") and cached.get("trend_chart_52w"):
                logger.info(
                    f"⚡ [Dispersion Cache Hit] {stock_id} 命中集保週快取 (基準週: {cached.get('date')})，0 網路請求秒讀"
                )
                return cached
        except Exception as e:
            logger.debug(f"集保快取判定異常: {e}")

    res = _fetch_dispersion_norway(stock_id)
    if not res or not res.get("trend_chart"):
        url = f"https://histock.tw/stock/large.aspx?no={stock_id}"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        try:
            r = _safe_get(url, headers=headers, timeout=15, retries=2)
            if r and r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                table = soup.find("table")
                if table:
                    rows = table.find_all("tr")
                    data_rows = []
                    for row in rows:
                        tds = [td.get_text(strip=True) for td in row.find_all(["td", "th"])]
                        if len(tds) >= 5 and tds[0] != "日期":
                            data_rows.append(tds)

                    if len(data_rows) >= 2:
                        latest = data_rows[0]
                        prev = data_rows[1]
                        raw_d = str(latest[0]).strip()
                        if re.match(r"^\d{8}$", raw_d):
                            norm_d = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
                        else:
                            norm_d = roc_to_iso(raw_d)
                        if not norm_d:
                            logger.warning(f"HiStock 集保日期格式異常 ({stock_id}): {raw_d!r}，略過寫入")
                        else:
                            cur_conc = _clean_number(latest[1])
                            prev_conc = _clean_number(prev[1])
                            diff_conc = round(cur_conc - prev_conc, 2)

                            res = {
                                "date": norm_d,
                                "concentration_ratio": cur_conc,
                                "concentration_diff": diff_conc,
                                "over_200_ratio": cur_conc,
                                "over_200_diff": diff_conc,
                                "under_10_ratio": 0.0,
                                "under_10_diff": 0.0,
                                "foreign_ratio": _clean_number(latest[2]),
                                "major_holder_ratio": _clean_number(latest[3]),
                                "director_ratio": _clean_number(latest[4])
                            }
        except Exception as e:
            logger.error(f"抓取 {stock_id} 集保大戶籌碼分散異常: {e}")

    # 若成功取得資料且提供 db，寫入 SQLite 快取供整週複用
    if res and db is not None and res.get("date"):
        try:
            db.save_dispersion_cache(stock_id, res["date"], res)
            logger.info(f"💾 [Dispersion Cache Saved] {stock_id} 已存入集保週快取 (基準週: {res['date']})")
        except Exception as e:
            logger.debug(f"儲存集保快取失敗: {e}")

    return res


def fetch_volume_profile_and_fundamentals(stock_id: str, anchor_date: Optional[str] = None) -> Dict[str, Any]:
    """
    計算 60 日價量分佈 (Volume Profile / 籌碼峰)、基本面估值 (PE, PB, Yield)
    以及近 3 個月日 K 線與均線資料 (MA5, MA20, MA60, Volume)
    """
    result = {
        "poc_low": 0.0,
        "poc_high": 0.0,
        "poc_volume_ratio": 0.0,
        "pe_ratio": 0.0,
        "pb_ratio": 0.0,
        "yield_pct": 0.0,
        "sector": "",
        "kline_data": None,
        "kline_1y": []
    }
    
    # 判斷上市或上櫃後綴
    ticker_symbols = [f"{stock_id}.TW", f"{stock_id}.TWO"]
    for sym in ticker_symbols:
        try:
            ticker = yf.Ticker(sym)
            df = ticker.history(period="1y")
            if not df.empty and len(df) >= 10:
                import pandas as pd
                # 若指定 anchor_date (例如盤中重跑前一日籌碼報告)，剔除尚未收盤或晚於 anchor_date 的盤中 K 棒
                if anchor_date:
                    df = df[df.index.strftime("%Y-%m-%d") <= anchor_date]
                    if df.empty or len(df) < 5:
                        continue

                # 0. 以交易所官方日成交資料 (含開高低收量) 校正最新一根 K 棒
                #    yfinance 盤後常出現當日 OHLC 為 NaN 或延遲，官方資料為收盤價唯一可信來源
                price_source = "yfinance"
                ohlc_estimated = False
                official = fetch_official_daily_quote(stock_id, target_date=anchor_date)
                if official:
                    o_date = pd.Timestamp(official["date"]).date()
                    last_date = df.index[-1].date()
                    row_vals = {
                        "Open": official["open"], "High": official["high"],
                        "Low": official["low"], "Close": official["close"],
                        "Volume": official["volume_shares"]
                    }
                    if o_date == last_date:
                        for k, v in row_vals.items():
                            df.loc[df.index[-1], k] = v
                        price_source = "official"
                    elif o_date > last_date and (not anchor_date or official["date"] <= anchor_date):
                        new_idx = pd.Timestamp(o_date).tz_localize(df.index.tz) if df.index.tz else pd.Timestamp(o_date)
                        df.loc[new_idx] = {**{c: 0.0 for c in df.columns}, **row_vals}
                        price_source = "official"

                if np.isnan(df["Close"].iloc[-1]):
                    # 官方資料不可得時，僅以 fast_info 補收盤價；開高低無法得知，標記為估計值
                    last_price = None
                    try:
                        last_price = float(ticker.fast_info.last_price)
                    except Exception:
                        pass
                    if last_price is not None and not np.isnan(last_price):
                        for k in ("Open", "High", "Low", "Close"):
                            if np.isnan(df[k].iloc[-1]):
                                df.loc[df.index[-1], k] = last_price
                        ohlc_estimated = True
                        price_source = "yfinance_fast_info"
                    else:
                        df = df.dropna(subset=["Close"])
                result["price_source"] = price_source
                result["price_date"] = df.index[-1].strftime("%Y-%m-%d")

                # 0.5 儲存完整 1 年期日 K 序列 (供 1 年期波段轉折高低點偵測與分點逐日帳本回測使用)
                result["kline_1y"] = [
                    {
                        "date": d.strftime("%Y-%m-%d"),
                        "Open": round(float(r["Open"]), 2),
                        "High": round(float(r["High"]), 2),
                        "Low": round(float(r["Low"]), 2),
                        "Close": round(float(r["Close"]), 2),
                        "Volume": int(r["Volume"] / 1000)
                    }
                    for d, r in df.iterrows()
                    if not np.isnan(r["Close"])
                ]

                # 1. 計算 60 日籌碼密集峰 (POC)
                df_60 = df.tail(60)
                p_min = df_60["Low"].min()
                p_max = df_60["High"].max()
                bins = np.linspace(p_min, p_max, 11)
                hist, edges = np.histogram(df_60["Close"], bins=bins, weights=df_60["Volume"])
                max_idx = int(np.argmax(hist))

                total_vol = hist.sum()
                poc_ratio = round((hist[max_idx] / total_vol) * 100, 2) if total_vol > 0 else 0.0

                result["poc_low"] = round(float(edges[max_idx]), 2)
                result["poc_high"] = round(float(edges[max_idx + 1]), 2)
                result["poc_volume_ratio"] = poc_ratio

                # 2. 基本面估值
                info = ticker.info or {}
                result["pe_ratio"] = round(float(info.get("trailingPE") or 0.0), 2)
                result["pb_ratio"] = round(float(info.get("priceToBook") or 0.0), 2)
                result["yield_pct"] = round(float(info.get("dividendYield") or 0.0), 2)
                result["sector"] = info.get("sector") or ""

                # 3. 近 3 個月日 K 線 (含 MA5, MA20, MA60 與成交量)
                ma5 = df["Close"].rolling(5).mean()
                ma20 = df["Close"].rolling(20).mean()
                ma60 = df["Close"].rolling(60).mean()

                df_3mo = df.tail(63)  # 約 3 個月交易日
                dates = [d.strftime("%Y-%m-%d") for d in df_3mo.index]
                candles = [
                    [
                        round(float(r["Open"]), 2),
                        round(float(r["Close"]), 2),
                        round(float(r["Low"]), 2),
                        round(float(r["High"]), 2)
                    ]
                    for _, r in df_3mo.iterrows()
                ]
                volumes = [int(v / 1000) for v in df_3mo["Volume"]]  # 單位：張

                tail_len = len(df_3mo)
                ma5_vals = [round(float(x), 2) if not np.isnan(x) else None for x in ma5.tail(tail_len)]
                ma20_vals = [round(float(x), 2) if not np.isnan(x) else None for x in ma20.tail(tail_len)]
                ma60_vals = [round(float(x), 2) if not np.isnan(x) else None for x in ma60.tail(tail_len)]

                result["kline_data"] = {
                    "dates": dates,
                    "candles": candles,
                    "volumes": volumes,
                    "ma5": ma5_vals,
                    "ma20": ma20_vals,
                    "ma60": ma60_vals
                }

                # 4. 技術面分析：5MA / 20MA / 60MA 均線交叉、多頭排列與放量偵測
                c = df["Close"]
                v = df["Volume"] / 1000  # 單位：張
                o = df["Open"]

                vol_ma5 = v.rolling(5).mean()
                vol_ma20 = v.rolling(20).mean()

                t_close = float(c.iloc[-1])
                t_open = float(o.iloc[-1])
                t_vol = float(v.iloc[-1])

                t_ma5 = float(ma5.iloc[-1]) if not np.isnan(ma5.iloc[-1]) else t_close
                y_ma5 = float(ma5.iloc[-2]) if len(ma5) >= 2 and not np.isnan(ma5.iloc[-2]) else t_ma5

                t_ma20 = float(ma20.iloc[-1]) if not np.isnan(ma20.iloc[-1]) else t_close
                y_ma20 = float(ma20.iloc[-2]) if len(ma20) >= 2 and not np.isnan(ma20.iloc[-2]) else t_ma20

                t_ma60 = float(ma60.iloc[-1]) if not np.isnan(ma60.iloc[-1]) else t_close
                y_ma60 = float(ma60.iloc[-2]) if len(ma60) >= 2 and not np.isnan(ma60.iloc[-2]) else t_ma60

                t_vol5 = float(vol_ma5.iloc[-1]) if not np.isnan(vol_ma5.iloc[-1]) else 0.0
                t_vol20 = float(vol_ma20.iloc[-1]) if not np.isnan(vol_ma20.iloc[-1]) else 0.0

                # 均線交叉判斷
                cross_5_20 = bool((y_ma5 <= y_ma20) and (t_ma5 > t_ma20))
                cross_5_60 = bool((y_ma5 <= y_ma60) and (t_ma5 > t_ma60))
                cross_20_60 = bool((y_ma20 <= y_ma60) and (t_ma20 > t_ma60))

                # 多頭排列判斷 (現價 > 5MA > 20MA > 60MA)
                is_bullish_alignment = bool(t_close >= t_ma5 >= t_ma20 >= t_ma60)

                # 放量出量判斷（含不含今日之前 5 日均量比與連兩日量增，用於量比價先行起漲偵測）
                vol_ratio_5 = round(t_vol / t_vol5, 2) if t_vol5 > 0 else 0.0
                prev5_vol_avg = float(v.iloc[-6:-1].mean()) if len(v) >= 6 else t_vol5
                vol_ratio_prev5 = round(t_vol / prev5_vol_avg, 2) if prev5_vol_avg > 0 else vol_ratio_5
                vol_consec_expand = bool(len(v) >= 3 and float(v.iloc[-1]) > float(v.iloc[-2]) > float(v.iloc[-3]))

                prev_close = float(c.iloc[-2]) if len(c) >= 2 else t_close
                change_pct = round((t_close - prev_close) / prev_close * 100, 2) if prev_close > 0 else 0.0
                prev2_close = float(c.iloc[-3]) if len(c) >= 3 else prev_close
                prev_change_pct = round((prev_close - prev2_close) / prev2_close * 100, 2) if prev2_close > 0 else 0.0
                is_vol_surge = bool((vol_ratio_5 >= 1.3) and (t_vol >= t_vol20))

                # 月線是否翻揚或走平
                ma20_slope_up = bool(t_ma20 >= y_ma20)
                is_red_k = None if ohlc_estimated else bool(t_close >= t_open)

                result["technical_signals"] = {
                    "close": round(t_close, 2),
                    "prev_close": round(prev_close, 2),
                    "change_pct": change_pct,
                    "prev_change_pct": prev_change_pct,
                    "open": round(t_open, 2),
                    "volume": int(t_vol),
                    "ma5": round(t_ma5, 2),
                    "ma20": round(t_ma20, 2),
                    "ma60": round(t_ma60, 2),
                    "vol_ma5": int(t_vol5),
                    "vol_ma20": int(t_vol20),
                    "vol_ratio_5": vol_ratio_5,
                    "vol_ratio_prev5": vol_ratio_prev5,
                    "vol_consec_expand": vol_consec_expand,
                    "cross_5_20": cross_5_20,
                    "cross_5_60": cross_5_60,
                    "cross_20_60": cross_20_60,
                    "is_bullish_alignment": is_bullish_alignment,
                    "is_vol_surge": is_vol_surge,
                    "ma20_slope_up": ma20_slope_up,
                    "is_red_k": is_red_k,
                    "ohlc_estimated": ohlc_estimated,
                    "price_source": price_source,
                    "price_date": result["price_date"]
                }
                break
        except Exception as e:
            logger.warning(f"以 {sym} 抓取籌碼峰與基本面異常: {e}")
            continue

    return result


def _normalize_news_source(raw_source: str, title: str = "", link: str = "") -> str:
    """標準化權威財經媒體名稱"""
    combined = f"{raw_source} {title} {link}".lower()
    if "moneydj" in combined or "嘉實" in combined or "fubon-ebrokerdj" in combined or "djinfo.cathaysec" in combined or "ebrokerdj" in combined:
        return "MoneyDJ 理財網"
    if "cnyes" in combined or "鉅亨" in combined:
        return "鉅亨網 Anue"
    if "经济日报" in combined or "經濟日報" in combined or "money.udn" in combined:
        return "經濟日報"
    if "工商時報" in combined or "工商" in combined or "ctee.com" in combined:
        return "工商時報"
    if "中央社" in combined or "cna.com" in combined:
        return "中央社財經"
    return raw_source.strip() or "權威財經媒體"


def _clean_news_title(title: str) -> str:
    """清理新聞標題尾端的媒體名稱、頻道標籤與多餘後綴"""
    t = str(title or "").strip()
    t = re.sub(
        r"\s*[-｜|]\s*(新聞\s*[-｜|]\s*)?(MoneyDJ(\s*理財網)?|鉅亨網|鉅亨號|經濟日報|工商時報|中央社|CNA|Yahoo奇摩股市).*$",
        "",
        t,
        flags=re.I,
    )
    t = re.sub(r"\s*\|\s*(?:產業熱點|基金天地|理財|證券|產業|股市).*$", "", t)
    t = re.sub(
        r"\s*[-｜|]\s*(?:頭條新聞|日報|證券|產業|要聞|國際|新聞|理財|總覽|焦點)\s*$",
        "",
        t,
    )
    t = re.sub(r"[\ue000-\uf8ff]", "", t)
    t = re.sub(r"^鉅亨速報\s*[-—:：]\s*", "", t)
    return t.strip()


def _title_similarity_key(title: str) -> str:
    """產生去重比對鍵（移除標點符號、空白與常見前綴）"""
    cleaned = re.sub(r"[\s\W_]+", "", _clean_news_title(title).lower())
    return cleaned


def _is_duplicate_title(title: str, seen_keys: List[str]) -> bool:
    """檢查標題是否與已選新聞高度重複（例如同篇重訊或法說會公告在不同媒體重複刊登）"""
    key = _title_similarity_key(title)
    if not key:
        return True
    is_fashuo = ("法說會" in title or "法人說明會" in title)
    is_factset = ("factset" in title.lower() and "目標價" in title)
    for sk in seen_keys:
        if key == sk or (len(key) >= 8 and (key in sk or sk in key)):
            return True
        if len(key) >= 10 and len(sk) >= 10 and key[:10] == sk[:10]:
            return True
        if is_fashuo and ("法說會" in sk or "法人說明會" in sk):
            return True
        if is_factset and ("factset" in sk and "目標價" in sk):
            return True
        # 計算字元集合重疊率 (Jaccard / Overlap)
        set_a, set_b = set(key), set(sk)
        overlap = len(set_a & set_b) / max(min(len(set_a), len(set_b)), 1)
        if overlap >= 0.78:
            return True
    return False


def _score_and_classify_news(
    title: str,
    source: str,
    pub_dt: Any,
    ref_dt: Any,
    scope: str,
    stock_id: str,
    stock_name: str,
    mode: str,
) -> Dict[str, Any]:
    """
    本地零 Token 量化重要性評分與多空語意分類器：
    綜合考量「媒體權威度 + 催化劑關鍵字權重 + 時效性」
    """
    score = 50.0

    # 1. 權威媒體權重 (優先加權 MoneyDJ 理財網 與 鉅亨網 Anue)
    if source == "MoneyDJ 理財網":
        score += 32.0
    elif source == "鉅亨網 Anue":
        score += 30.0
    elif source in ("經濟日報", "工商時報", "中央社財經"):
        score += 24.0

    # 2. 個股直接關聯度加權
    if scope == "stock":
        if stock_name and stock_name in title:
            score += 25.0
        if stock_id and stock_id in title:
            score += 15.0

    # 3. 重大基本面與籌碼催化劑關鍵字加權
    high_impact_kw = [
        "法說", "財報", "營收", "EPS", "毛利率", "目標價", "Factset", "FactSet",
        "澄清", "重訊", "重大訊息", "庫藏股", "股利", "配息", "資本支出", "擴產",
        "訂單", "出貨", "外資", "投信", "法人", "台積電", "輝達", "AI", "聯準會", "央行", "關稅"
    ]
    for kw in high_impact_kw:
        if kw.lower() in title.lower():
            score += 10.0

    # 4. 判斷多空語意標籤 (sentiment)
    bull_kw = [
        "創高", "新高", "大增", "成長", "調升", "上修", "買超", "看旺", "樂觀",
        "突破", "加碼", "優於預期", "強攻", "點讚", "獲認證", "滿載", "提前", "利多"
    ]
    bear_kw = [
        "衰退", "下滑", "下修", "調降", "賣超", "提款", "重挫", "暴跌", "跌破",
        "保守", "虧損", "裁員", "利空", "衝擊", "失守", "壓回", "砍單", "警示"
    ]
    official_kw = ["法說會", "法人說明會", "澄清", "公告", "董事會", "股東會", "重訊"]

    bull_hits = sum(1 for k in bull_kw if k in title)
    bear_hits = sum(1 for k in bear_kw if k in title)
    is_official = any(k in title for k in official_kw)

    if is_official and bull_hits == 0 and bear_hits == 0:
        sentiment = "📢 重訊/法說"
        sentiment_tone = "official"
        score += 8.0
    elif bull_hits > bear_hits:
        sentiment = "🔥 利多催化"
        sentiment_tone = "bull"
        score += 6.0 * bull_hits
    elif bear_hits > bull_hits:
        sentiment = "⚠️ 利空警訊"
        sentiment_tone = "bear"
        score += 6.0 * bear_hits
    else:
        sentiment = "📊 焦點動態" if scope == "stock" else "🌐 總經盤勢"
        sentiment_tone = "neutral"

    # 5. 時效性權重衰減 (日報強調近 48 小時，週報涵蓋近 7~10 日高影響力事件)
    if pub_dt and ref_dt:
        age_hours = max(0.0, (ref_dt - pub_dt).total_seconds() / 3600.0)
        if mode == "daily":
            if age_hours <= 36:
                score += 30.0
            elif age_hours <= 72:
                score += 15.0
            else:
                score -= min(30.0, (age_hours - 72) * 0.25)
        else:  # weekly
            if age_hours <= 168:  # 7 days
                score += 20.0
            else:
                score -= min(25.0, (age_hours - 168) * 0.15)

    return {
        "score": round(score, 1),
        "sentiment": sentiment,
        "sentiment_tone": sentiment_tone,
    }


def _fetch_google_rss_news(query: str, max_items: int = 25) -> List[Dict[str, Any]]:
    """透過 Google News RSS 檢索指定權威媒體網域之新聞"""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    from datetime import timezone, timedelta

    tw_tz = timezone(timedelta(hours=8))
    url = "https://news.google.com/rss/search"
    params = {
        "q": query,
        "hl": "zh-TW",
        "gl": "TW",
        "ceid": "TW:zh-Hant",
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    results: List[Dict[str, Any]] = []
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=12)
        if resp.status_code != 200:
            return results
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:max_items]:
            raw_title = item.findtext("title") or ""
            link = item.findtext("link") or ""
            pub_str = item.findtext("pubDate") or ""
            raw_src = item.findtext("source") or ""

            pub_dt = None
            pub_display = ""
            if pub_str:
                try:
                    dt = parsedate_to_datetime(pub_str).astimezone(tw_tz)
                    pub_dt = dt
                    pub_display = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pub_display = pub_str[:16]

            source_name = _normalize_news_source(raw_src, raw_title, link)
            clean_t = _clean_news_title(raw_title)
            if not clean_t:
                continue

            results.append({
                "title": clean_t,
                "source": source_name,
                "pub_date": pub_display,
                "pub_dt": pub_dt,
                "url": link,
            })
    except Exception as e:
        logger.warning(f"Google News RSS 抓取異常 ({query}): {e}")
    return results


def _fetch_cnyes_direct_news(stock_id: str, stock_name: str, limit: int = 15) -> List[Dict[str, Any]]:
    """從鉅亨網 Anue 官方台股新聞 API 抓取最新即時頭條與個股動態"""

    tw_tz = timezone(timedelta(hours=8))
    url = f"https://api.cnyes.com/media/api/v1/newslist/category/tw_stock?limit={limit}"
    headers = {"User-Agent": "Mozilla/5.0"}
    results: List[Dict[str, Any]] = []
    try:
        resp = _safe_get(url, headers=headers, timeout=10, retries=1)
        if not resp or resp.status_code != 200:
            return results
        data_list = (resp.json().get("items") or {}).get("data") or []
        for row in data_list:
            raw_title = row.get("title") or ""
            news_id = row.get("newsId")
            pub_ts = row.get("publishAt")
            if not raw_title or not news_id:
                continue
            # 過濾掉與本股無關之其他小股盤中速報
            if "盤中速報" in raw_title and stock_id not in raw_title and (not stock_name or stock_name not in raw_title):
                continue

            pub_dt = None
            pub_display = ""
            if pub_ts:
                try:
                    dt = datetime.fromtimestamp(int(pub_ts), tz=tw_tz)
                    pub_dt = dt
                    pub_display = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pass

            clean_t = _clean_news_title(raw_title)
            results.append({
                "title": clean_t,
                "source": "鉅亨網 Anue",
                "pub_date": pub_display,
                "pub_dt": pub_dt,
                "url": f"https://news.cnyes.com/news/id/{news_id}",
            })
    except Exception as e:
        logger.debug(f"鉅亨網 API 抓取異常: {e}")
    return results


_NOISE_PATTERNS = (
    "近5日買超", "近5日賣超", "盤中速報", "融資排行", "融券排行",
    "股價拉至漲停", "股價跌停", "線圖", "分時圖", "走勢圖", "技術分析",
    "個股報價", "技術線圖",
    "股價很讚", "無內文", "討論區", "Yahoo奇摩股市", "- 查詢",
    "標借證券", "彙總表", "買超個股", "賣超個股", "買賣超排行",
    "權證", "押價內外", "選逾", "最牛一輪", "權傾多空", "強強滾", "兩檔",
    "國內基金", "收益平準金", "配息來源", "受保護的內容",
    "搜尋結果", "BiyaPay",
)
_RANKING_NOISE_RE = re.compile(
    r"(?:融資|融券|券資比|外資|投信|自營商|法人|主力|當沖|成交量|周轉率|週轉率|漲跌幅|買超|賣超).*排行"
    r"|排行前\s*\d+\s*名|前\s*\d+\s*名排行"
    r"|(?:上市|上櫃).*(?:融資|融券|券資比).*(?:增加|減少|前\s*\d+\s*名)"
    r"|單一券商歷史明細"
    r"|新聞內容-[0-9A-Fa-f-]{12,}"
    r"|近\s*\d+\s*日(?:買超|賣超)"
    r"|認購\s*\(售\)"
    r"|-\s*總覽\s*$"
    r"|-\s*持股\b"
    r"|(?:^|\s)-\s*查詢\s*$"
)
_MACRO_BRACKET_OK_RE = re.compile(
    r"台股|大盤|美股|盤前|盤後|匯市|債市|總經|法人|外資|央行|聯準會|Fed|ETF|加權|台指",
    re.I,
)
_MACRO_STRICT_KEYWORDS = (
    "台股", "大盤", "加權", "台指", "美股", "費半", "那斯達克", "道瓊", "標普",
    "聯準會", "Fed", "央行", "新台幣", "匯率", "關稅", "景氣",
    "三大法人", "外資買超", "外資賣超", "外資提款", "外資回補", "台積電",
)
_MACRO_SINGLE_STOCK_EXCLUDE_RE = re.compile(
    r"法說|股東會|董事會|重訊|澄清|除息|庫藏股|增資|更名|factset|\(\d{4}(?:-TW)?\)",
    re.I,
)
_TW_STOCK_MAP_CACHE: Optional[Dict[str, str]] = None


def _get_tw_stock_map_cached() -> Dict[str, str]:
    global _TW_STOCK_MAP_CACHE
    if _TW_STOCK_MAP_CACHE is not None:
        return _TW_STOCK_MAP_CACHE
    p = Path("data/tw_stock_map.json")
    try:
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _TW_STOCK_MAP_CACHE = {str(k).strip(): str(v).strip() for k, v in raw.items() if k and v}
                return _TW_STOCK_MAP_CACHE
    except Exception:
        pass
    _TW_STOCK_MAP_CACHE = {}
    return _TW_STOCK_MAP_CACHE


def _load_stock_superstring_collisions(stock_id: str, stock_name: str) -> List[str]:
    """Return other listed stock names that strictly contain `stock_name` (e.g., 長榮航太 for 長榮航)."""
    sn = str(stock_name or "").strip()
    if len(sn) < 2:
        return []
    smap = _get_tw_stock_map_cached()
    out: List[str] = []
    for code, name in smap.items():
        if code == str(stock_id).strip():
            continue
        if name and name != sn and sn in name:
            out.append(name)
    out.sort(key=len, reverse=True)
    return out


def _title_matches_target_stock(title: str, stock_id: str, stock_name: str = "") -> bool:
    """Strict title-level entity match preventing substring collisions (e.g., 長榮航 vs 長榮航太)."""
    t = str(title or "").strip()
    if not t:
        return False
    norm_t = re.sub(r"\s+", "", t)
    sid = str(stock_id or "").strip()
    if sid and re.search(rf"(?<!\d){re.escape(sid)}(?!\d)", norm_t):
        return True
    sn = re.sub(r"\s+", "", str(stock_name or "").strip())
    if not sn:
        return False
    if sn not in norm_t:
        return False
    # Strip longer colliding company names first (e.g. remove 長榮航太 before checking 長榮航)
    stripped = norm_t
    for col in _load_stock_superstring_collisions(sid, sn):
        col_norm = re.sub(r"\s+", "", col)
        if col_norm and col_norm in stripped:
            stripped = stripped.replace(col_norm, "")
    return sn in stripped


def _is_true_macro_headline(title: str) -> bool:
    """Return True only for genuine market-wide / macro headlines (rejecting single-stock news)."""
    t = str(title or "").strip()
    if not t:
        return False
    if _MACRO_SINGLE_STOCK_EXCLUDE_RE.search(t):
        return False
    if re.match(r"^\s*[\u4e00-\u9fffA-Za-z0-9]{2,6}\s*[:：]", t):
        return False
    bm = re.match(r"^\s*[〈《]([^〉》]{2,12})[〉》]", t)
    if bm and not _MACRO_BRACKET_OK_RE.search(bm.group(1)):
        return False
    return any(kw.lower() in t.lower() for kw in _MACRO_STRICT_KEYWORDS)


def _is_noise_news_title(title: str) -> bool:
    """判斷新聞標題是否為排行表／報價頁／券商明細／權證／基金靜態頁／GUID 等非催化雜訊"""
    t = str(title or "").strip()
    if not t:
        return True
    if any(np_str in t for np_str in _NOISE_PATTERNS):
        return True
    return bool(_RANKING_NOISE_RE.search(t))


def fetch_authoritative_financial_news(
    stock_id: str,
    stock_name: str = "",
    anchor_date: Optional[str] = None,
    mode: str = "daily",
    top_k: int = 5,
    max_stock_news: int = 4,
    min_macro_news: int = 1,
) -> List[Dict[str, Any]]:
    """
    採集當日 (daily) 或當週 (weekly) 前 5 大權威財經新聞：
    - 核心媒體：MoneyDJ 理財網 (moneydj.com) ✕ 鉅亨網 (cnyes.com)
    - 備援白名單：經濟日報 (money.udn.com)、工商時報 (ctee.com.tw)、中央社 (cna.com.tw)
    - 混合配比：優先選入 3~4 則「🎯 個股焦點」新聞 + 1~2 則「🌐 台股總經」重磅新聞（不足自動互補滿 5 則）
    """

    tw_tz = timezone(timedelta(hours=8))
    ref_dt = datetime.now(tz=tw_tz)
    if anchor_date:
        try:
            parsed_d = datetime.strptime(anchor_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=tw_tz
            )
            if parsed_d < ref_dt:
                ref_dt = parsed_d
        except Exception:
            pass

    name_part = f'"{stock_name}" OR "{stock_id}"' if stock_name and stock_name != stock_id else f'"{stock_id}"'
    name_intitle = (
        f'intitle:"{stock_name}" OR intitle:"{stock_id}"'
        if stock_name and stock_name != stock_id
        else f'intitle:"{stock_id}"'
    )
    stock_time_filter = "when:7d" if mode == "daily" else "when:14d"
    macro_time_filter = "when:2d" if mode == "daily" else "when:7d"
    max_stock_age_days = 14 if mode == "daily" else 21
    max_macro_age_days = 3 if mode == "daily" else 7

    def _within_max_age(pub_dt: Any, max_days: int) -> bool:
        if pub_dt is None:
            return True
        try:
            age_days = (ref_dt - pub_dt).total_seconds() / 86400.0
            return age_days <= float(max_days)
        except Exception:
            return True

    # 1. 抓取個股專屬新聞 (優先 intitle 精準鎖定標題命中本股之權威媒體報導)
    q_stock_primary = (
        f"({name_intitle}) "
        f"(site:moneydj.com OR site:cnyes.com OR site:ctee.com.tw OR site:money.udn.com) "
        f"{stock_time_filter}"
    )
    raw_stock_news = _fetch_google_rss_news(q_stock_primary, max_items=24)

    # 若 intitle 少於 3 則，補充一般引號檢索並交由下方嚴格標題比對把關
    if len(raw_stock_news) < 3:
        q_stock_broad = (
            f"({name_part}) "
            f"(site:moneydj.com OR site:cnyes.com OR site:ctee.com.tw OR site:money.udn.com) "
            f"{stock_time_filter}"
        )
        raw_stock_news.extend(_fetch_google_rss_news(q_stock_broad, max_items=20))

    # 若仍少於 3 則，自動由中央社 / 自由財經遞補
    if len(raw_stock_news) < 3:
        q_stock_fallback = f"({name_intitle}) (site:cna.com.tw OR site:ec.ltn.com.tw) {stock_time_filter}"
        raw_stock_news.extend(_fetch_google_rss_news(q_stock_fallback, max_items=10))

    # 2. 抓取台股大盤與總經重磅新聞 (MoneyDJ 理財網 ✕ 鉅亨網 Anue，排除單股法說/權證/彙總表)
    q_macro = (
        '("台股" OR "大盤" OR "美股" OR "費半" OR "聯準會" OR "央行") '
        f"-法說 -權證 -彙總表 -盤中速報 -近5日 (site:moneydj.com OR site:cnyes.com) {macro_time_filter}"
    )
    raw_macro_news = _fetch_google_rss_news(q_macro, max_items=20)
    raw_macro_news.extend(_fetch_cnyes_direct_news(stock_id, stock_name, limit=12))

    scored_stock: List[Dict[str, Any]] = []
    seen_keys: List[str] = []

    for item in raw_stock_news:
        t = item["title"]
        if _is_noise_news_title(t):
            continue
        if not _within_max_age(item.get("pub_dt"), max_stock_age_days):
            continue
        if not _title_matches_target_stock(t, stock_id, stock_name):
            continue
        if _is_duplicate_title(t, seen_keys):
            continue
        seen_keys.append(_title_similarity_key(t))

        meta = _score_and_classify_news(
            t, item["source"], item.get("pub_dt"), ref_dt, "stock", stock_id, stock_name, mode
        )
        scored_stock.append({
            "title": t,
            "source": item["source"],
            "pub_date": item["pub_date"],
            "url": item["url"],
            "scope": "🎯 個股焦點",
            "sentiment": meta["sentiment"],
            "sentiment_tone": meta["sentiment_tone"],
            "score": meta["score"],
        })

    scored_stock.sort(key=lambda x: x["score"], reverse=True)

    scored_macro: List[Dict[str, Any]] = []
    for item in raw_macro_news:
        t = item["title"]
        if _is_noise_news_title(t):
            continue
        # 若總經列表剛好抓到本股新聞，自動歸類為個股焦點
        is_self = _title_matches_target_stock(t, stock_id, stock_name)
        if is_self:
            if not _within_max_age(item.get("pub_dt"), max_stock_age_days):
                continue
        else:
            if not _within_max_age(item.get("pub_dt"), max_macro_age_days):
                continue
            if not _is_true_macro_headline(t):
                continue
        if _is_duplicate_title(t, seen_keys):
            continue
        seen_keys.append(_title_similarity_key(t))
        scope_type = "stock" if is_self else "macro"
        meta = _score_and_classify_news(
            t, item["source"], item.get("pub_dt"), ref_dt, scope_type, stock_id, stock_name, mode
        )
        entry = {
            "title": t,
            "source": item["source"],
            "pub_date": item["pub_date"],
            "url": item["url"],
            "scope": "🎯 個股焦點" if is_self else "🌐 台股總經",
            "sentiment": meta["sentiment"],
            "sentiment_tone": meta["sentiment_tone"],
            "score": meta["score"],
        }
        if is_self:
            scored_stock.append(entry)
        else:
            scored_macro.append(entry)

    scored_stock.sort(key=lambda x: x["score"], reverse=True)
    scored_macro.sort(key=lambda x: x["score"], reverse=True)

    # 3. 混合配比組裝 Top 5 (個股焦點最多 max_stock_news 則 + 台股總經至少 min_macro_news 則，不足自動互補)
    selected_stock = scored_stock[:max_stock_news]
    needed_macro = max(min_macro_news, top_k - len(selected_stock))
    selected_macro = scored_macro[:needed_macro]

    combined = selected_stock + selected_macro
    if len(combined) < top_k and len(scored_stock) > len(selected_stock):
        extra = scored_stock[len(selected_stock) : len(selected_stock) + (top_k - len(combined))]
        combined.extend(extra)

    final_list = combined[:top_k]

    def _parse_sort_key(item: Dict[str, Any]) -> str:
        raw = str(item.get("pub_date") or item.get("published_at") or "")
        m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?", raw)
        if m:
            y = m.group(1)
            mo = f"{int(m.group(2)):02d}"
            d = f"{int(m.group(3)):02d}"
            h = f"{int(m.group(4)):02d}" if m.group(4) else "00"
            mi = f"{int(m.group(5)):02d}" if m.group(5) else "00"
            s = f"{int(m.group(6)):02d}" if m.group(6) else "00"
            return f"{y}-{mo}-{d} {h}:{mi}:{s}"
        m2 = re.search(r"(\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}):(\d{1,2}))?", raw)
        if m2:
            mo = f"{int(m2.group(1)):02d}"
            d = f"{int(m2.group(2)):02d}"
            h = f"{int(m2.group(3)):02d}" if m2.group(3) else "00"
            mi = f"{int(m2.group(4)):02d}" if m2.group(4) else "00"
            return f"9999-{mo}-{d} {h}:{mi}:00"
        return raw

    # 永遠優先排列「🎯 個股焦點」（由新到舊），再排「🌐 台股總經」（由新到舊）
    stock_final = [n for n in final_list if "總經" not in str(n.get("scope") or "")]
    macro_final = [n for n in final_list if "總經" in str(n.get("scope") or "")]
    stock_final.sort(key=_parse_sort_key, reverse=True)
    macro_final.sort(key=_parse_sort_key, reverse=True)
    final_list = stock_final + macro_final
    for idx, n in enumerate(final_list, 1):
        n["rank"] = idx

    return final_list


def _date_to_quarter_label(iso_date: str) -> str:
    """Convert quarter-end date `YYYY-MM-DD` to `YYYYQ#` label."""
    s = str(iso_date or "").strip()
    if len(s) >= 7 and s[4] == "-":
        yr = s[:4]
        try:
            mo = int(s[5:7])
            q = (mo - 1) // 3 + 1
            return f"{yr}Q{q}"
        except ValueError:
            pass
    return s


def evaluate_quarterly_margin_trend(
    quarters: List[Dict[str, Any]],
    rev_yoy: Optional[float] = None,
) -> Dict[str, Any]:
    """Pure evaluator for quarterly gross/operating margin trend & revenue-vs-profit divergence."""
    valid = [q for q in (quarters or []) if isinstance(q, dict) and q.get("date")]
    valid.sort(key=lambda x: str(x["date"]))
    if not valid:
        return {
            "available": False,
            "quarters": [],
            "latest_quarter": "",
            "gross_margin_pct": None,
            "operating_margin_pct": None,
            "eps": None,
            "gm_qoq_pp": None,
            "om_qoq_pp": None,
            "gm_streak_down": 0,
            "profit_divergence_warn": False,
            "three_rates_improving": False,
            "tag": "",
            "tone": "neutral",
            "compact_text": "",
            "alert_text": "",
        }

    latest = valid[-1]
    prev = valid[-2] if len(valid) >= 2 else None
    gm_now = latest.get("gross_margin_pct")
    om_now = latest.get("operating_margin_pct")
    eps_now = latest.get("eps")
    gm_qoq = (
        round(float(gm_now) - float(prev["gross_margin_pct"]), 2)
        if (prev is not None and gm_now is not None and prev.get("gross_margin_pct") is not None)
        else None
    )
    om_qoq = (
        round(float(om_now) - float(prev["operating_margin_pct"]), 2)
        if (prev is not None and om_now is not None and prev.get("operating_margin_pct") is not None)
        else None
    )

    gm_streak_down = 0
    for i in range(len(valid) - 1, 0, -1):
        cur_gm = valid[i].get("gross_margin_pct")
        prv_gm = valid[i - 1].get("gross_margin_pct")
        if cur_gm is not None and prv_gm is not None and float(cur_gm) < float(prv_gm) - 0.05:
            gm_streak_down += 1
        else:
            break

    rev_div = bool(
        rev_yoy is not None
        and float(rev_yoy) >= 10.0
        and gm_qoq is not None
        and gm_qoq <= -1.5
    )
    profit_div_warn = bool(gm_streak_down >= 2 or rev_div)
    three_rates_improving = bool(
        gm_qoq is not None
        and om_qoq is not None
        and gm_qoq > 0
        and om_qoq > 0
        and (eps_now is None or float(eps_now) > 0)
    )

    parts = [str(latest.get("quarter") or _date_to_quarter_label(str(latest["date"])))]
    if gm_now is not None:
        qoq_txt = f"({gm_qoq:+.1f}pp)" if gm_qoq is not None else ""
        parts.append(f"毛利{float(gm_now):.1f}%{qoq_txt}")
    if om_now is not None:
        parts.append(f"營益{float(om_now):.1f}%")
    if eps_now is not None:
        parts.append(f"EPS {float(eps_now):.2f}")
    compact_text = " ".join(parts)

    tag = ""
    tone = "neutral"
    alert_text = ""
    if rev_div:
        tag = "🚨營收獲利背離"
        tone = "danger"
        alert_text = f"月營收高成長(YoY {float(rev_yoy):+.1f}%)但季毛利率下滑 {gm_qoq:+.1f}pp，提防增收不增利"
    elif gm_streak_down >= 2:
        tag = f"⚠️毛利連{gm_streak_down}季下滑"
        tone = "warn"
        alert_text = f"季毛利率連 {gm_streak_down} 季走滑（最新季變動 {gm_qoq:+.1f}pp），留意獲利壓縮風險"
    elif three_rates_improving:
        tag = "💎三率改善"
        tone = "bull"
        alert_text = f"季毛利率({gm_qoq:+.1f}pp)與營益率({om_qoq:+.1f}pp)同步回升"

    return {
        "available": True,
        "quarters": valid[-6:],
        "latest_quarter": str(latest.get("quarter") or _date_to_quarter_label(str(latest["date"]))),
        "latest_date": str(latest["date"]),
        "gross_margin_pct": round(float(gm_now), 2) if gm_now is not None else None,
        "operating_margin_pct": round(float(om_now), 2) if om_now is not None else None,
        "eps": round(float(eps_now), 2) if eps_now is not None else None,
        "gm_qoq_pp": gm_qoq,
        "om_qoq_pp": om_qoq,
        "gm_streak_down": gm_streak_down,
        "profit_divergence_warn": profit_div_warn,
        "three_rates_improving": three_rates_improving,
        "tag": tag,
        "tone": tone,
        "compact_text": compact_text,
        "alert_text": alert_text,
    }


def fetch_quarterly_financials(
    stock_id: str,
    db: Any = None,
    ttl_days: int = 30,
    force_refresh: bool = False,
    rev_yoy: Optional[float] = None,
    timeout: int = 12,
) -> Dict[str, Any]:
    """Fetch quarterly gross margin / operating margin / EPS from FinMind free REST API with 30-day SQLite cache."""
    import os

    sid = str(stock_id or "").strip()
    if not sid:
        return {"available": False, "reason": "empty_stock_id"}

    if db is not None and not force_refresh and hasattr(db, "get_quarterly_financials_cache"):
        try:
            cached = db.get_quarterly_financials_cache(sid, ttl_days=ttl_days)
            if cached and isinstance(cached.get("quarters"), list) and cached["quarters"]:
                ev = evaluate_quarterly_margin_trend(cached["quarters"], rev_yoy=rev_yoy)
                ev["source"] = "cache"
                return ev
        except Exception as exc:
            logger.debug(f"讀取季財報快取失敗 ({sid}): {exc}")

    start_date = (datetime.now(_TW_TZ).date() - timedelta(days=730)).strftime("%Y-%m-%d")
    url = (
        "https://api.finmindtrade.com/api/v4/data"
        f"?dataset=TaiwanStockFinancialStatements&data_id={sid}&start_date={start_date}"
    )
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    fm_tok = (os.environ.get("FINMIND_TOKEN") or "").strip()
    if fm_tok:
        headers["Authorization"] = f"Bearer {fm_tok}"

    try:
        resp = _safe_get(url, headers=headers, timeout=timeout, retries=1)
        if not resp or resp.status_code != 200:
            code_txt = f"HTTP {resp.status_code}" if resp is not None else "no_response"
            return {"available": False, "reason": code_txt}
        payload = resp.json()
        if payload.get("status") != 200 or not isinstance(payload.get("data"), list):
            return {"available": False, "reason": str(payload.get("msg") or "invalid_payload")}
        rows = payload["data"]
        if not rows:
            return {"available": False, "reason": "empty_data"}

        by_date: Dict[str, Dict[str, float]] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            d_str = str(r.get("date") or "").strip()[:10]
            t_str = str(r.get("type") or "").strip()
            if not d_str or t_str not in ("Revenue", "GrossProfit", "OperatingIncome", "IncomeAfterTaxes", "EPS"):
                continue
            try:
                val = float(r.get("value"))
            except (TypeError, ValueError):
                continue
            by_date.setdefault(d_str, {})[t_str] = val

        quarters: List[Dict[str, Any]] = []
        for d_str in sorted(by_date.keys())[-6:]:
            bucket = by_date[d_str]
            rev = bucket.get("Revenue")
            gp = bucket.get("GrossProfit")
            op = bucket.get("OperatingIncome")
            ni = bucket.get("IncomeAfterTaxes")
            eps = bucket.get("EPS")
            gm_pct = round(gp / rev * 100.0, 2) if (rev and rev > 0 and gp is not None) else None
            om_pct = round(op / rev * 100.0, 2) if (rev and rev > 0 and op is not None) else None
            quarters.append({
                "date": d_str,
                "quarter": _date_to_quarter_label(d_str),
                "revenue": rev,
                "gross_profit": gp,
                "operating_income": op,
                "net_income": ni,
                "gross_margin_pct": gm_pct,
                "operating_margin_pct": om_pct,
                "eps": round(eps, 2) if eps is not None else None,
            })

        if not quarters:
            return {"available": False, "reason": "no_parsed_quarters"}

        ev = evaluate_quarterly_margin_trend(quarters, rev_yoy=rev_yoy)
        ev["source"] = "finmind"
        if db is not None and hasattr(db, "save_quarterly_financials_cache"):
            try:
                db.save_quarterly_financials_cache(sid, {"quarters": quarters, "source": "finmind"})
            except Exception as exc:
                logger.debug(f"寫入季財報快取失敗 ({sid}): {exc}")
        return ev
    except Exception as exc:
        logger.debug(f"FinMind 季財報抓取失敗 ({sid}): {exc}")
        return {"available": False, "reason": str(exc)}


