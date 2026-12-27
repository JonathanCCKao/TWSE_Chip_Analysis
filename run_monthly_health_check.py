"""
Monthly Full-Project Health Check (Cloud & Local)
=================================================
Runs 4 comprehensive audit pillars once a month (TW days 1-7 via `--monthly-auto`,
or anytime manually / via GitHub Actions `mode=health`):
1. Full Unit Test Suite (includes `test_project_docs_and_configs_stay_consistent`)
2. Data Freshness & Caches (`cb_active_cache.json`, `latest_elite_radar.json`, `chips.db` TDCC)
3. Live 50% Ground-Truth Audit on latest Strategy 3 HTML (`elite_broker_daily_*.html`)
4. Portal & Core Config Integrity (`index.html` links + JSON configs)

Generates a UX-first HTML report under `reports/health/health_YYYYMM.html`, persists
`health_YYYYMM.json` & `latest_health.json`, and delivers a Gmail summary email
only once per run via `--send-email` or `--send-pending-email` (after Pages push).
"""

import argparse
import datetime
import html
import json
import random
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TW_TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_OUT_DIR = ROOT / "reports" / "health"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
PAGES_BASE = "https://jonathancckao.github.io/TWSE_Chip_Analysis"

CORE_JSON_FILES = [
    "config.json",
    "data/elite_brokers_registry.json",
    "data/ctci_9933_key_brokers.json",
    "data/custom_key_brokers.json",
    "data/cb_active_cache.json",
    "data/company_geo_map.json",
]


def _roc_to_iso(roc_s: str) -> str:
    s = str(roc_s or "").strip().replace("/", "").replace("-", "")
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def should_skip_monthly_auto(
    tw_today: datetime.date,
    out_dir: Path,
    target_month: str,
) -> Tuple[bool, str]:
    """Return `(skip, reason)` for `--monthly-auto` (TW days 1-7, once per month)."""
    if tw_today.day > 7:
        return True, f"今日為 {tw_today.isoformat()}（非每月 1～7 日），略過月度健檢。"
    marker = out_dir / f"health_{target_month}.json"
    if marker.exists():
        return True, f"本月健檢報表已存在（{marker}），略過重複執行。"
    return False, ""


def run_unit_tests_check(root: Path = ROOT) -> Dict[str, Any]:
    """Run full `unittest` suite including docs/configs consistency guard."""
    try:
        res = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    except Exception as exc:
        return {
            "name": "單元測試與文件設定一致性守門",
            "status": "FAIL",
            "summary": f"測試執行異常：{exc}",
            "details": [str(exc)],
            "total_tests": 0,
            "passed_tests": 0,
        }

    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    m_ran = re.search(r"Ran\s+(\d+)\s+tests?", combined)
    total = int(m_ran.group(1)) if m_ran else 0
    if res.returncode == 0 and total > 0:
        return {
            "name": "單元測試與文件設定一致性守門",
            "status": "PASS",
            "summary": f"{total}/{total} 項測試全數通過（含文件與設定一致性守門）",
            "details": [],
            "total_tests": total,
            "passed_tests": total,
        }

    fail_lines = [
        ln.strip()
        for ln in combined.splitlines()
        if ln.startswith(("FAIL:", "ERROR:", "AssertionError"))
    ][:12]
    if not fail_lines:
        fail_lines = [ln.strip() for ln in combined.splitlines()[-10:] if ln.strip()]
    return {
        "name": "單元測試與文件設定一致性守門",
        "status": "FAIL",
        "summary": f"測試未通過（exit={res.returncode}，共 {total} 項）",
        "details": fail_lines,
        "total_tests": total,
        "passed_tests": max(0, total - len([l for l in fail_lines if l.startswith(("FAIL:", "ERROR:"))])),
    }


def check_data_freshness_and_caches(root: Path = ROOT) -> Dict[str, Any]:
    """Check CB cache, latest Strategy 3 DATA_GATE/0050 date, and chips.db TDCC week."""
    warnings: List[str] = []
    fails: List[str] = []
    notes: List[str] = []

    # 1. CB active cache
    cb_cache = root / "data" / "cb_active_cache.json"
    if not cb_cache.exists():
        fails.append("缺少 data/cb_active_cache.json 本地可轉債快取")
    else:
        try:
            cb_obj = json.loads(cb_cache.read_text(encoding="utf-8"))
            cb_map = cb_obj.get("cb_map") if isinstance(cb_obj, dict) else None
            upd = str(cb_obj.get("updated_at") or "") if isinstance(cb_obj, dict) else ""
            if not isinstance(cb_map, dict) or len(cb_map) < 100:
                fails.append(f"CB 快取發行人數異常過少：{len(cb_map) if isinstance(cb_map, dict) else 0}")
            elif "9933" not in cb_map:
                fails.append("CB 快取缺少基準標的 9933（中鼎二）")
            else:
                notes.append(f"CB 快取正常：{len(cb_map)} 家發行人（基準日 {upd or '未知'}）")
        except Exception as exc:
            fails.append(f"CB 快取解析失敗：{exc}")

    # 2. Latest Strategy 3 DATA_GATE & 0050 date
    latest_er = root / "reports" / "elite_radar" / "latest_elite_radar.json"
    if not latest_er.exists():
        warnings.append("找不到 reports/elite_radar/latest_elite_radar.json")
    else:
        try:
            er = json.loads(latest_er.read_text(encoding="utf-8"))
            td = str(er.get("trade_date") or "")
            dq = er.get("data_quality") or {}
            mr = er.get("market_regime_0050") or {}
            if dq:
                if not dq.get("ok"):
                    warnings.append(f"策略三 DATA_GATE 警示：{'; '.join(dq.get('warnings') or [])}")
                else:
                    notes.append(f"策略三 ({td}) DATA_GATE PASS（顯示 {dq.get('stats', {}).get('displayed_unique', '?')} 檔）")
            else:
                warnings.append(f"策略三 ({td}) 缺少 data_quality 欄位")
            mr_date = str(mr.get("date") or "")
            if mr.get("available") and mr_date and td and mr_date < td:
                warnings.append(f"0050 大盤濾網日期 ({mr_date}) 落後策略三基準日 ({td})")
            elif mr.get("available"):
                notes.append(f"0050 大盤濾網最新：{mr_date} 收盤 {mr.get('close')} ({mr.get('source', 'unknown')})")
        except Exception as exc:
            fails.append(f"latest_elite_radar.json 解析失敗：{exc}")

    # 3. chips.db TDCC freshness
    db_path = root / "data" / "chips.db"
    if not db_path.exists():
        warnings.append("找不到 data/chips.db")
    else:
        try:
            from src.db import ChipDatabase
            expected_wk = ChipDatabase.get_expected_tdcc_release_date()
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT MAX(week_date), COUNT(DISTINCT stock_id) FROM tdcc_weekly_history").fetchone()
            conn.close()
            max_wk = str(row[0] or "") if row else ""
            cnt_sids = int(row[1] or 0) if row else 0
            if not max_wk:
                warnings.append("chips.db tdcc_weekly_history 為空")
            elif expected_wk and max_wk < expected_wk:
                warnings.append(f"chips.db 集保最新週 ({max_wk}) 落後應發布週 ({expected_wk})")
            else:
                notes.append(f"chips.db 集保最新週：{max_wk}（共 {cnt_sids} 檔）")
        except Exception as exc:
            warnings.append(f"chips.db 集保檢查失敗：{exc}")

    if fails:
        status = "FAIL"
        summary = f"偵測到 {len(fails)} 項嚴重快取／資料異常"
    elif warnings:
        status = "WARN"
        summary = f"偵測到 {len(warnings)} 項資料新鮮度提示"
    else:
        status = "PASS"
        summary = "CB 快取、策略三 DATA_GATE、0050 與 chips.db 集保皆最新"
    return {
        "name": "資料新鮮度與快取檢查",
        "status": status,
        "summary": summary,
        "details": fails + warnings + notes,
    }


def audit_latest_elite_report_50pct(root: Path = ROOT, skip_live: bool = False) -> Dict[str, Any]:
    """Randomly sample 50% of stocks in latest Strategy 3 HTML and compare with live official data."""
    if skip_live:
        return {
            "name": "策略三日報 50% 隨機真實數據抽檢",
            "status": "PASS",
            "summary": "已略過即時外部抽檢（--skip-live-audit）",
            "details": [],
            "sampled": 0,
            "passed": 0,
        }

    er_dir = root / "reports" / "elite_radar"
    files = sorted(er_dir.glob("elite_broker_daily_*.html")) if er_dir.exists() else []
    if not files:
        return {
            "name": "策略三日報 50% 隨機真實數據抽檢",
            "status": "WARN",
            "summary": "查無 elite_broker_daily_*.html 可供抽檢",
            "details": [],
            "sampled": 0,
            "passed": 0,
        }

    report_path = files[-1]
    m_date = re.search(r"(\d{8})", report_path.name)
    if not m_date:
        return {
            "name": "策略三日報 50% 隨機真實數據抽檢",
            "status": "WARN",
            "summary": f"無法解析報告日期：{report_path.name}",
            "details": [],
            "sampled": 0,
            "passed": 0,
        }
    ymd = m_date.group(1)
    trade_date = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"

    html_text = report_path.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(html_text, "html.parser")
    m_tdcc = re.search(r"const\s+TDCC_DATA\s*=\s*(\{.*?\});\s*\n", html_text, re.S)
    tdcc_html = json.loads(m_tdcc.group(1)) if m_tdcc else {}

    rows_by_sid: Dict[str, Dict[str, Any]] = {}
    for tr in soup.select("tbody tr"):
        tds = tr.find_all("td")
        if len(tds) < 8:
            continue
        c0 = tds[0].get_text(" ", strip=True)
        msid = re.match(r"^(\d{4})\s+(\S+)\s*(?:↗\s*)?\[(市|櫃)\]", c0)
        if not msid:
            continue
        sid, name, mkt = msid.group(1), msid.group(2), msid.group(3)
        if sid not in rows_by_sid:
            p_txt = tds[3].get_text(" ", strip=True).replace(",", "")
            mp = re.search(r"[\d.]+", p_txt)
            rows_by_sid[sid] = {
                "sid": sid,
                "name": name,
                "mkt": mkt,
                "price": float(mp.group()) if mp else 0.0,
                "cb_txt": tds[6].get_text(" ", strip=True),
                "tdcc_modal": tdcc_html.get(sid) or {},
            }

    all_sids = sorted(rows_by_sid.keys())
    if not all_sids:
        return {
            "name": "策略三日報 50% 隨機真實數據抽檢",
            "status": "WARN",
            "summary": f"{report_path.name} 未解析到任何個股列",
            "details": [],
            "sampled": 0,
            "passed": 0,
        }

    rng = random.Random(int(ymd))
    sample_sids = sorted(rng.sample(all_sids, (len(all_sids) + 1) // 2))

    # Fetch live ground truth
    notes: List[str] = []
    twse_mi: Dict[str, float] = {}
    try:
        r = requests.get(
            f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json",
            headers=HEADERS,
            timeout=20,
        ).json()
        for tbl in r.get("tables") or []:
            if "每日收盤行情" in str(tbl.get("title") or ""):
                f = tbl["fields"]
                ic, ip = f.index("證券代號"), f.index("收盤價")
                for row in tbl.get("data") or []:
                    try:
                        twse_mi[str(row[ic]).strip()] = float(str(row[ip]).replace(",", ""))
                    except Exception:
                        pass
                break
    except Exception as exc:
        notes.append(f"TWSE MI_INDEX 連線失敗，略過上市收盤比對：{exc}")

    tpex_close: Dict[str, float] = {}
    tpex_date = ""
    try:
        tpex_rows = requests.get(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
            headers=HEADERS,
            timeout=20,
        ).json()
        if isinstance(tpex_rows, list) and tpex_rows:
            tpex_date = _roc_to_iso(str(tpex_rows[0].get("Date") or ""))
            if tpex_date == trade_date:
                for row in tpex_rows:
                    try:
                        tpex_close[str(row.get("SecuritiesCompanyCode") or "").strip()] = float(
                            str(row.get("Close") or "").replace(",", "")
                        )
                    except Exception:
                        pass
            else:
                notes.append(f"TPEx OpenAPI 目前日期 ({tpex_date}) ≠ 報告日 ({trade_date})，略過上櫃價比對")
    except Exception as exc:
        notes.append(f"TPEx close quotes 連線失敗，略過上櫃價比對：{exc}")

    from run_elite_broker_radar import classify_cb_badge
    from src.cb_tracker import fetch_active_cb_map_with_status
    from src.db import ChipDatabase
    from src.screener import _fetch_norway_tdcc_history

    cb_map, cb_meta = fetch_active_cb_map_with_status(force_refresh=True, timeout=25, retries=3)
    if cb_meta.get("source") != "live":
        notes.append(f"CB 即時來源降級 ({cb_meta.get('source')})，基準日 {cb_meta.get('date') or '無'}")

    expected_wk_at_report = ""
    try:
        td_dt = datetime.datetime.fromisoformat(trade_date + "T21:45:00+08:00")
        expected_wk_at_report = ChipDatabase.get_expected_tdcc_release_date(td_dt)
    except Exception:
        pass

    norway_gt: Dict[str, List[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_fetch_norway_tdcc_history, sid): sid for sid in sample_sids}
        for fut, sid in futs.items():
            try:
                norway_gt[sid] = fut.result() or []
            except Exception:
                norway_gt[sid] = []

    mismatches: List[str] = []
    passed_cnt = 0
    for sid in sample_sids:
        rec = rows_by_sid[sid]
        errs: List[str] = []

        # Price check
        gt_p = twse_mi.get(sid) if rec["mkt"] == "市" else tpex_close.get(sid)
        if gt_p is not None and abs(rec["price"] - gt_p) > 0.06:
            errs.append(f"收盤 {rec['price']}≠{gt_p}")

        # CB check
        if cb_meta.get("available"):
            raw_cbs = cb_map.get(sid) or []
            gt_cb, _ = classify_cb_badge({
                "cb_available": True,
                "price": gt_p or rec["price"],
                "cbs": [
                    {
                        "bond_code": c["bond_code"],
                        "name": c["short_name"],
                        "out_yi": round(c["outstanding_yi"], 1),
                        "rem_pct": c["remaining_ratio"],
                        "init_conv": c["init_conv_price"],
                        "eff_conv": c["effective_conv_price"],
                        "is_locked": c["is_locked"],
                        "age_days": c["age_days"],
                    }
                    for c in raw_cbs
                ],
            })
            if rec["cb_txt"].strip() != gt_cb:
                errs.append(f"CB {rec['cb_txt']}≠{gt_cb}")

        # TDCC check (compare against latest week expected on report trade_date)
        modal = rec["tdcc_modal"]
        html_wk = str(modal.get("week_date") or ((modal.get("dates") or [""])[-1]))
        html_o200 = modal.get("o200")
        gt_hist = norway_gt.get(sid) or []
        if gt_hist and html_wk:
            gt_map = {h["week_date"]: h["over_200_ratio"] for h in gt_hist}
            if expected_wk_at_report and html_wk < expected_wk_at_report and expected_wk_at_report in gt_map:
                errs.append(f"集保落後 {html_wk}<{expected_wk_at_report}")
            elif html_wk in gt_map and html_o200 is not None and abs(float(html_o200) - float(gt_map[html_wk])) > 0.15:
                errs.append(f"集保大戶比 {html_o200}≠{gt_map[html_wk]}")

        if errs:
            mismatches.append(f"{sid} {rec['name']}({rec['mkt']}): {' / '.join(errs)}")
        else:
            passed_cnt += 1

    if mismatches:
        return {
            "name": "策略三日報 50% 隨機真實數據抽檢",
            "status": "FAIL",
            "summary": f"{report_path.name} 抽檢 {len(sample_sids)}/{len(all_sids)} 檔：{passed_cnt} 通過 / {len(mismatches)} 異常",
            "details": mismatches[:20] + notes,
            "sampled": len(sample_sids),
            "passed": passed_cnt,
            "report_name": report_path.name,
        }

    status = "WARN" if notes and any("失敗" in n or "降級" in n for n in notes) else "PASS"
    return {
        "name": "策略三日報 50% 隨機真實數據抽檢",
        "status": status,
        "summary": f"{report_path.name} 抽檢 {len(sample_sids)}/{len(all_sids)} 檔：{passed_cnt}/{len(sample_sids)} 全數一致",
        "details": notes,
        "sampled": len(sample_sids),
        "passed": passed_cnt,
        "report_name": report_path.name,
    }


def check_portal_and_configs(root: Path = ROOT) -> Dict[str, Any]:
    """Verify core JSON configs parse cleanly and root `index.html` links latest reports."""
    issues: List[str] = []
    notes: List[str] = []

    for rel in CORE_JSON_FILES:
        jp = root / rel
        if not jp.exists():
            issues.append(f"缺少核心設定／快取檔：{rel}")
            continue
        try:
            obj = json.loads(jp.read_text(encoding="utf-8"))
            if not isinstance(obj, dict) or not obj:
                issues.append(f"JSON 結構異常或為空：{rel}")
        except Exception as exc:
            issues.append(f"JSON 格式錯誤 ({rel})：{exc}")

    idx = root / "index.html"
    if not idx.exists():
        issues.append("缺少 GitHub Pages 首頁 index.html")
    else:
        idx_txt = idx.read_text(encoding="utf-8", errors="ignore")
        er_files = sorted((root / "reports" / "elite_radar").glob("elite_broker_daily_*.html"))
        if er_files and er_files[-1].name not in idx_txt:
            issues.append(f"index.html 未連結最新策略三日報：{er_files[-1].name}")
        else:
            notes.append("index.html 已連結最新策略三日報")
        sc_files = sorted((root / "reports" / "screener").glob("weekly_screener_*.html"))
        if sc_files and sc_files[-1].name not in idx_txt:
            issues.append(f"index.html 未連結最新潛力股週報：{sc_files[-1].name}")
        else:
            notes.append("index.html 已連結最新潛力股週報")

    return {
        "name": "首頁入口與核心設定檔檢查",
        "status": "FAIL" if issues else "PASS",
        "summary": f"發現 {len(issues)} 項設定或連結問題" if issues else f"{len(CORE_JSON_FILES)} 份 JSON 與 index.html 連結完整",
        "details": issues + notes,
    }


GITHUB_WATCHED_REPOS = [
    ("FinMind/FinMind", "台股季財報／集保／借券數據源"),
    ("microsoft/markitdown", "法說會簡報 PDF 轉 Markdown"),
    ("docling-project/docling", "複雜財報表格與 XBRL 解析"),
    ("ranaroussi/quantstats", "策略 Sharpe／最大回撤體檢"),
    ("TauricResearch/TradingAgents", "多空辯論 Multi-Agent 架構"),
    ("Sinotrade/Shioaji", "永豐金台股即時行情 API"),
    ("finlab-python/finlab-notebooks", "台股 CB／量化回測範例"),
]

_SPAM_REPO_KEYWORDS = ("crypto", "binance", "solana", "memecoin", "airdrop", "ethereum", "web3", "nft", "polymarket")


def _resolve_github_token() -> str:
    import os

    tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        from src.picks_io import resolve_key_dir

        tf = resolve_key_dir() / "git_token.txt"
        if tf.exists():
            return tf.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def check_github_ecosystem_radar(root: Path, skip_live: bool = False) -> Dict[str, Any]:
    """Pillar 5 (Mode B): Track reputable watched repos & discover high-star recent quant/TWSE tools."""
    import urllib.parse
    import urllib.request

    if skip_live:
        return {
            "name": "GitHub 開源工具生態巡檢",
            "status": "PASS",
            "summary": f"略過線上 GitHub 巡檢 (--skip-live-audit)｜追蹤名單 {len(GITHUB_WATCHED_REPOS)} 個專案",
            "details": [f"追蹤：{name}（{desc}）" for name, desc in GITHUB_WATCHED_REPOS],
        }

    tok = _resolve_github_token()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "twse-chip-health-radar"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    def _gh_get(url: str) -> Any:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8"))

    now_dt = datetime.datetime.now(TW_TZ).date()
    recent_cutoff = (now_dt - datetime.timedelta(days=45)).isoformat()
    pushed_cutoff = (now_dt - datetime.timedelta(days=60)).isoformat()
    watched_set = {name.lower() for name, _ in GITHUB_WATCHED_REPOS}

    details: List[str] = []
    recent_releases = 0
    watched_ok = 0
    for full_name, desc in GITHUB_WATCHED_REPOS:
        try:
            info = _gh_get(f"https://api.github.com/repos/{full_name}")
            stars = int(info.get("stargazers_count") or 0)
            pushed = str(info.get("pushed_at") or "")[:10]
            rel_txt = ""
            try:
                rel = _gh_get(f"https://api.github.com/repos/{full_name}/releases/latest")
                tag = str(rel.get("tag_name") or "").strip()
                pub = str(rel.get("published_at") or "")[:10]
                if tag and pub >= recent_cutoff:
                    rel_txt = f"｜🆕 近期新版 {tag} ({pub})"
                    recent_releases += 1
            except Exception:
                pass
            details.append(f"追蹤：{full_name} (★{stars:,}｜更新 {pushed}) — {desc}{rel_txt}")
            watched_ok += 1
        except Exception as exc:
            details.append(f"追蹤略過：{full_name}（{type(exc).__name__}）")

    discoveries: List[str] = []
    try:
        q = f"(taiwan stock OR quantitative finance OR financial statements OR earnings call) stars:>=300 pushed:>={pushed_cutoff}"
        s_url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": q, "sort": "stars", "order": "desc", "per_page": 15}
        )
        s_res = _gh_get(s_url)
        for item in (s_res.get("items") or []):
            fn = str(item.get("full_name") or "")
            r_desc = str(item.get("description") or "").strip()
            blob = f"{fn} {r_desc}".lower()
            if not fn or fn.lower() in watched_set or any(sp in blob for sp in _SPAM_REPO_KEYWORDS):
                continue
            stars = int(item.get("stargazers_count") or 0)
            html_url = str(item.get("html_url") or "")
            discoveries.append(f"新發現：{fn} (★{stars:,}) — {r_desc[:70]}｜{html_url}")
            if len(discoveries) >= 4:
                break
        details.extend(discoveries)
    except Exception as exc:
        details.append(f"新專案探索略過：{type(exc).__name__}（不影響系統健康判定）")

    if watched_ok == 0 and not discoveries:
        return {
            "name": "GitHub 開源工具生態巡檢",
            "status": "WARN",
            "summary": "無法連線 GitHub API（可能遇速率限制），不影響系統正常運作",
            "details": details,
        }
    return {
        "name": "GitHub 開源工具生態巡檢",
        "status": "PASS",
        "summary": f"已巡檢 {watched_ok}/{len(GITHUB_WATCHED_REPOS)} 個口碑專案（近期新版 {recent_releases} 個）・推薦新發現 {len(discoveries)} 個",
        "details": details,
    }


def check_wave_forensics_learning_summary(root: Path = ROOT) -> Dict[str, Any]:
    """Pillar 6: Aggregate weekly big-wave forensics & pending candidate broker proposals."""
    from src.wave_forensics import summarize_monthly_wave_learnings

    return summarize_monthly_wave_learnings(root=root)


def compute_overall_verdict(pillars: List[Dict[str, Any]]) -> str:
    statuses = {p.get("status") for p in pillars}
    if "FAIL" in statuses:
        return "FAIL"
    if "WARN" in statuses:
        return "WARN"
    return "PASS"


def build_health_html_report(report: Dict[str, Any]) -> str:
    """Render mobile-friendly UX-first monthly health check HTML report."""
    verdict = report["verdict"]
    month_fmt = f"{report['month'][:4]}-{report['month'][4:6]}"
    badge_map = {
        "PASS": ("🟢 全部通過", "#ecfdf5", "#047857", "#a7f3d0"),
        "WARN": ("🟡 有降級／提示", "#fffbeb", "#b45309", "#fde68a"),
        "FAIL": ("🔴 偵測到異常", "#fef2f2", "#b91c1c", "#fecaca"),
    }
    v_lbl, v_bg, v_fg, v_bd = badge_map.get(verdict, badge_map["WARN"])

    cards_html = []
    for p in report["pillars"]:
        pl, pbg, pfg, pbd = badge_map.get(p["status"], badge_map["WARN"])
        d_html = "".join(f"<li>{html.escape(str(d))}</li>" for d in (p.get("details") or []))
        ul_html = f"<ul>{d_html}</ul>" if d_html else '<div class="muted">無異常項目</div>'
        cards_html.append(
            f'<section class="card" style="border-left:4px solid {pfg};">'
            f'<div class="chead"><strong>{html.escape(p["name"])}</strong>'
            f'<span class="pill" style="background:{pbg};color:{pfg};border:1px solid {pbd};">{pl}</span></div>'
            f'<div class="csum">{html.escape(p["summary"])}</div>'
            f'{ul_html}</section>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>月度全專案健檢報告 ({month_fmt})</title>
  <style>
    body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans TC","Microsoft JhengHei",sans-serif; background:#f3f5f9; color:#111827; line-height:1.5; }}
    header {{ background:linear-gradient(135deg,#162238,#1e2f4d); color:#fff; padding:18px 16px; }}
    .wrap {{ max-width:960px; margin:0 auto; padding:0 14px; }}
    .htop {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; }}
    h1 {{ margin:0; font-size:1.2rem; }}
    .back {{ color:#c5d4ec; text-decoration:none; font-size:0.84rem; border:1px solid rgba(255,255,255,.25); padding:4px 10px; border-radius:8px; }}
    .sub {{ font-size:0.82rem; color:#c5d4ec; margin-top:6px; }}
    .verdict {{ background:{v_bg}; color:{v_fg}; border:1px solid {v_bd}; border-radius:12px; padding:12px 16px; margin:14px 0; font-weight:700; font-size:0.98rem; }}
    .card {{ background:#fff; border-radius:12px; padding:14px 16px; margin:10px 0; box-shadow:0 1px 4px rgba(0,0,0,.05); }}
    .chead {{ display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }}
    .pill {{ font-size:0.74rem; font-weight:700; padding:2px 9px; border-radius:999px; }}
    .csum {{ margin-top:6px; font-size:0.9rem; color:#334155; font-weight:600; }}
    ul {{ margin:8px 0 0 18px; padding:0; font-size:0.82rem; color:#475569; }}
    .muted {{ margin-top:6px; font-size:0.8rem; color:#94a3b8; }}
  </style>
</head>
<body>
  <header>
    <div class="wrap">
      <div class="htop">
        <h1>🩺 台股籌碼分析 — 月度全專案健檢 ({html.escape(month_fmt)})</h1>
        <a class="back" href="../../index.html">← 回戰報總覽</a>
      </div>
      <div class="sub">健檢執行時間：{html.escape(report["generated_at"])} (UTC+8)｜自動化項目：全量單元測試／快取與新鮮度／策略三 50% 抽檢／Portal 與 JSON／GitHub 開源工具巡檢</div>
    </div>
  </header>
  <main class="wrap">
    <div class="verdict">總結判定：{v_lbl}｜PASS {sum(1 for p in report["pillars"] if p["status"]=="PASS")} / WARN {sum(1 for p in report["pillars"] if p["status"]=="WARN")} / FAIL {sum(1 for p in report["pillars"] if p["status"]=="FAIL")}</div>
    {"".join(cards_html)}
  </main>
</body>
</html>"""


def build_health_email_content(report: Dict[str, Any], report_filename: str) -> Tuple[str, str]:
    verdict = report["verdict"]
    month_fmt = f"{report['month'][:4]}-{report['month'][4:6]}"
    pillars = report["pillars"]
    t_pillar = next((p for p in pillars if "單元測試" in p["name"]), {})
    a_pillar = next((p for p in pillars if "50%" in p["name"]), {})
    fail_cnt = sum(1 for p in pillars if p["status"] == "FAIL")
    warn_cnt = sum(1 for p in pillars if p["status"] == "WARN")

    if verdict == "PASS":
        subject = (
            f"✅ 【月度專案健檢通過】 {month_fmt} ｜ "
            f"測試 {t_pillar.get('passed_tests', 0)}/{t_pillar.get('total_tests', 0)} OK・"
            f"50% 抽檢 {a_pillar.get('passed', 0)}/{a_pillar.get('sampled', 0)}"
        )
        hdr_bg = "#047857"
        v_text = "🟢 全部綠燈通過"
    elif verdict == "WARN":
        subject = f"⚠️ 【月度專案健檢提示】 {month_fmt} ｜ {warn_cnt} 項降級／注意事項"
        hdr_bg = "#b45309"
        v_text = f"🟡 有 {warn_cnt} 項降級／注意事項"
    else:
        subject = f"🚨 【月度專案健檢異常警戒】 {month_fmt} ｜ 偵測到 {fail_cnt} 項異常請處理"
        hdr_bg = "#b91c1c"
        v_text = f"🔴 偵測到 {fail_cnt} 項異常（請優先處理）"

    online_url = f"{PAGES_BASE}/reports/health/{report_filename}"
    rows_html = []
    for p in pillars:
        icon = "🟢" if p["status"] == "PASS" else ("🟡" if p["status"] == "WARN" else "🔴")
        rows_html.append(
            f'<tr><td style="padding:8px 10px;border-bottom:1px solid #e5e7eb;font-weight:700;">{icon} {html.escape(p["name"])}</td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #e5e7eb;">{html.escape(p["summary"])}</td></tr>'
        )
    email_html = f"""<!DOCTYPE html>
<html><body style="font-family:'Segoe UI','Noto Sans TC',sans-serif;background:#f3f5f9;padding:16px;color:#111827;">
  <div style="max-width:680px;margin:0 auto;background:#fff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background:{hdr_bg};color:#fff;padding:16px 20px;">
      <div style="font-size:18px;font-weight:700;">🩺 月度全專案健檢 ({html.escape(month_fmt)})</div>
      <div style="font-size:13px;opacity:.92;margin-top:4px;">{html.escape(v_text)}｜{html.escape(report["generated_at"])}</div>
    </div>
    <div style="padding:16px 20px;">
      <table style="width:100%;border-collapse:collapse;font-size:13px;">{"".join(rows_html)}</table>
      <div style="margin-top:16px;text-align:center;">
        <a href="{online_url}" style="display:inline-block;background:#1e3a8a;color:#fff;text-decoration:none;padding:10px 20px;border-radius:8px;font-weight:700;font-size:13px;">📱 一鍵開啟完整健檢報告</a>
      </div>
      <p style="font-size:12px;color:#64748b;margin-top:14px;">完整明細已夾帶附件（{html.escape(report_filename)}）。若有 🔴 異常，直接將紅燈項目貼給 AI 協助修復即可。</p>
    </div>
  </div>
</body></html>"""
    return subject, email_html


def deliver_health_email(report: Dict[str, Any], html_path: Path, dry_run: bool = False) -> bool:
    from src.mailer import ChipReportMailer
    subject, email_html = build_health_email_content(report, html_path.name)
    mailer = ChipReportMailer()
    if not dry_run and not mailer.app_password:
        print("[ERROR] 未設定 GMAIL_APP_PASSWORD，無法寄出健檢信")
        return False
    return mailer._deliver_email(subject, email_html, [html_path], dry_run=dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Monthly Full-Project Health Check")
    parser.add_argument("--month", default="", help="Target month YYYYMM (default: TW today)")
    parser.add_argument("--monthly-auto", action="store_true", help="Only run on TW days 1-7 if month report missing")
    parser.add_argument("--skip-live-audit", action="store_true", help="Skip live external 50% audit")
    parser.add_argument("--send-email", action="store_true", help="Send Gmail summary immediately after generating")
    parser.add_argument("--send-pending-email", action="store_true", help="Only email latest_health.json if not yet emailed today")
    parser.add_argument("--force-send", action="store_true", help="Force email send with --send-pending-email")
    parser.add_argument("--dry-run", action="store_true", help="Dry-run email delivery without SMTP send")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    tw_now = datetime.datetime.now(TW_TZ)
    tw_today = tw_now.date()
    out_dir: Path = args.out_dir
    latest_json = out_dir / "latest_health.json"

    # Fast path for workflow email step after GitHub Pages commit
    if args.send_pending_email:
        if not latest_json.exists():
            print("[SKIP] --send-pending-email: 尚無 latest_health.json。")
            return 0
        rep = json.loads(latest_json.read_text(encoding="utf-8"))
        gen_date = str(rep.get("generated_at") or "")[:10]
        if not args.force_send and (rep.get("emailed") is True or gen_date != tw_today.isoformat()):
            print(f"[SKIP] --send-pending-email: 無今日待寄健檢報告（generated={gen_date}, emailed={rep.get('emailed')}）。")
            return 0
        month_s = str(rep.get("month") or tw_today.strftime("%Y%m"))
        html_path = out_dir / f"health_{month_s}.html"
        if not html_path.exists():
            print(f"[WARN] 找不到健檢附件 {html_path}，略過寄信。")
            return 0
        ok = deliver_health_email(rep, html_path, dry_run=args.dry_run)
        if ok and not args.dry_run:
            rep["emailed"] = True
            latest_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
            m_json = out_dir / f"health_{month_s}.json"
            if m_json.exists():
                m_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if ok else 1

    target_month = args.month.strip() or tw_today.strftime("%Y%m")
    if args.monthly_auto:
        skip, reason = should_skip_monthly_auto(tw_today, out_dir, target_month)
        if skip:
            print(f"[SKIP] --monthly-auto: {reason}")
            return 0

    print(f"[INFO] 開始執行月度全專案健檢｜月份={target_month}｜時間={tw_now.strftime('%Y-%m-%d %H:%M')}")
    pillars = [
        run_unit_tests_check(ROOT),
        check_data_freshness_and_caches(ROOT),
        audit_latest_elite_report_50pct(ROOT, skip_live=args.skip_live_audit),
        check_portal_and_configs(ROOT),
        check_github_ecosystem_radar(ROOT, skip_live=args.skip_live_audit),
        check_wave_forensics_learning_summary(ROOT),
    ]
    verdict = compute_overall_verdict(pillars)
    report = {
        "month": target_month,
        "generated_at": tw_now.strftime("%Y-%m-%d %H:%M"),
        "verdict": verdict,
        "emailed": False,
        "pillars": pillars,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / f"health_{target_month}.html"
    json_path = out_dir / f"health_{target_month}.json"
    html_path.write_text(build_health_html_report(report), encoding="utf-8")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    latest_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[HEALTH_CHECK] VERDICT={verdict}｜報表={html_path}")
    for p in pillars:
        print(f"  [{p['status']}] {p['name']}: {p['summary']}")

    if args.send_email:
        ok = deliver_health_email(report, html_path, dry_run=args.dry_run)
        if ok and not args.dry_run:
            report["emailed"] = True
            json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            latest_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
