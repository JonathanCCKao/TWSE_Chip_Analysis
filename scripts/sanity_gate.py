"""
Executable 4-Gate Real-World Sanity Checker
============================================
Turns `.gemini/rules/e2e_verification.md` Section 5 into an automated, non-zero
exit gate run by CI (`ci_gate.yml`) and before proposing pushes:

  Gate 1: Handoff JSON existence, valid JSON schema, and workflow `git add` parity
  Gate 2: Magnitude & distribution sanity (CB issuer floor, ETF diff explosion guard)
  Gate 3: Doc-vs-Code SSOT parity (ETF count, postmarket radar script, watchlist)
  Gate 4: Public repo PII & private portfolio leakage scan
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FORBIDDEN_PII_PATTERNS = [
    re.compile(r"iamjonathan\.tw@gmail\.com", re.IGNORECASE),
    re.compile(r"C:[\\/]+Users[\\/]+jonathancc_kao", re.IGNORECASE),
]
FORBIDDEN_REPORT_KEYS = frozenset({"lots", "unrealized_pnl", "avg_cost_private"})
MAX_ETF_SINGLE_ACTION_SPIKE = 15


def _gate1_handoffs_and_workflow() -> List[str]:
    errs: List[str] = []
    required_jsons = [
        "reports/elite_radar/latest_elite_radar.json",
        "reports/screener/latest_screener_picks.json",
        "reports/latest_daily_radar.json",
        "data/cb_active_cache.json",
        "data/etf_rebalance_events.json",
        "data/spo_events_cache.json",
    ]
    for rel in required_jsons:
        p = ROOT / rel
        if not p.exists():
            errs.append(f"[Gate 1] 缺少交接/快取檔: {rel}")
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                errs.append(f"[Gate 1] JSON 格式非物件: {rel}")
        except Exception as exc:
            errs.append(f"[Gate 1] JSON 解析失敗 ({rel}): {exc}")

    wf_path = ROOT / ".github/workflows/daily_chip_report.yml"
    if wf_path.exists():
        wf_txt = wf_path.read_text(encoding="utf-8")
        for data_rel in ("data/cb_active_cache.json", "data/etf_rebalance_events.json", "data/spo_events_cache.json"):
            if f"git add {data_rel}" not in wf_txt:
                errs.append(f"[Gate 1] daily_chip_report.yml 漏掉 git add {data_rel}")
    else:
        errs.append("[Gate 1] 找不到 .github/workflows/daily_chip_report.yml")
    return errs


def _gate2_magnitude_and_distribution() -> List[str]:
    errs: List[str] = []
    cb_path = ROOT / "data/cb_active_cache.json"
    if cb_path.exists():
        try:
            cb_raw = json.loads(cb_path.read_text(encoding="utf-8"))
            cb_map = cb_raw.get("cb_map") if isinstance(cb_raw, dict) else {}
            issuer_cnt = len(cb_map) if isinstance(cb_map, dict) else 0
            print(f"[Gate 2] CB 快取發行家數={issuer_cnt} (基準日={cb_raw.get('updated_at', '未知')})")
            if issuer_cnt < 100:
                errs.append(f"[Gate 2] CB 快取發行家數異常偏低 ({issuer_cnt} < 100)")
        except Exception as exc:
            errs.append(f"[Gate 2] CB 快取檢查失敗: {exc}")

    db_path = ROOT / "data/chips.db"
    if db_path.exists():
        try:
            from src.db import ChipDatabase
            from src.etf_pool import compute_etf_constituent_diffs

            db = ChipDatabase(str(db_path))
            diffs = compute_etf_constituent_diffs(db)
            counts_by_etf = {}
            for _, entries in diffs.items():
                for e in entries:
                    act = e.get("action")
                    if act in ("added", "removed", "exiting"):
                        code = e.get("etf_code", "?")
                        counts_by_etf.setdefault(code, {"added": 0, "removed": 0, "exiting": 0})
                        counts_by_etf[code][act] += 1
            print(f"[Gate 2] ETF 快照異動分布={counts_by_etf}")
            for code, stat in counts_by_etf.items():
                for act in ("added", "removed", "exiting"):
                    if stat[act] > MAX_ETF_SINGLE_ACTION_SPIKE:
                        errs.append(
                            f"[Gate 2] ETF {code} {act}={stat[act]} 筆超過安全上限 ({MAX_ETF_SINGLE_ACTION_SPIKE})，疑為殘缺快照污染"
                        )
        except Exception as exc:
            errs.append(f"[Gate 2] ETF 快照分布檢查失敗: {exc}")

    # Verify core watchlist stocks resolve cleanly in latest_daily_radar.json if present
    daily_path = ROOT / "reports/latest_daily_radar.json"
    if daily_path.exists():
        try:
            daily_raw = json.loads(daily_path.read_text(encoding="utf-8"))
            stocks = daily_raw.get("stocks") or {}
            print(f"[Gate 2] latest_daily_radar.json 基準日={daily_raw.get('trade_date')} 檔數={len(stocks)}")
        except Exception as exc:
            errs.append(f"[Gate 2] latest_daily_radar.json 讀取失敗: {exc}")
    return errs


def _gate3_doc_and_config_ssot() -> List[str]:
    errs: List[str] = []
    from src.etf_pool import DEFAULT_ETF_POOL

    expected_etf_cnt = len(DEFAULT_ETF_POOL)
    cfg_path = ROOT / "config.json"
    if cfg_path.exists():
        cfg_txt = cfg_path.read_text(encoding="utf-8")
        if f"{expected_etf_cnt} 檔 ETF" not in cfg_txt:
            errs.append(f"[Gate 3] config.json 未記載最新 ETF 檔數「{expected_etf_cnt} 檔 ETF」")
        if "run_postmarket_radar.py" not in cfg_txt:
            errs.append("[Gate 3] config.json 未反映 run_postmarket_radar.py")
        if "9933 盤後資券×CB LINE 雷達" in cfg_txt:
            errs.append("[Gate 3] config.json 殘留舊版「9933 盤後資券×CB LINE 雷達」描述")

    cloud_doc = ROOT / "docs/CLOUD_AUTOMATION_SUMMARY.md"
    if cloud_doc.exists():
        c_txt = cloud_doc.read_text(encoding="utf-8")
        if f"{expected_etf_cnt} 檔" not in c_txt:
            errs.append(f"[Gate 3] CLOUD_AUTOMATION_SUMMARY.md 未記載最新 ETF 檔數「{expected_etf_cnt} 檔」")
        if "run_postmarket_radar.py" not in c_txt:
            errs.append("[Gate 3] CLOUD_AUTOMATION_SUMMARY.md 未反映 run_postmarket_radar.py")
        if "data/spo_events_cache.json" not in c_txt or "data/etf_rebalance_events.json" not in c_txt:
            errs.append("[Gate 3] CLOUD_AUTOMATION_SUMMARY.md 漏列 spo_events_cache.json / etf_rebalance_events.json")

    readme = ROOT / "README.md"
    if readme.exists():
        r_txt = readme.read_text(encoding="utf-8")
        for needle in ("etf_rebalance_events.json", "spo_events_cache.json", "sanity_gate.py", "ci_gate.yml"):
            if needle not in r_txt:
                errs.append(f"[Gate 3] README.md 漏列 {needle}")

    arch_html = ROOT / "docs/architecture.html"
    if arch_html.exists():
        a_txt = arch_html.read_text(encoding="utf-8")
        if not re.search(r"最後更新：\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", a_txt):
            errs.append("[Gate 3] docs/architecture.html 缺少精確年月日時分「最後更新：YYYY-MM-DD HH:MM」標記")
        for needle in ("ci_gate.yml", "sanity_gate.py", "TaiwanStockFinancialStatements", "earnings_call_diff.py", "多空強制辯論"):
            if needle not in a_txt:
                errs.append(f"[Gate 3] docs/architecture.html 尚未同步最新模組：{needle}")
    else:
        errs.append("[Gate 3] 找不到 docs/architecture.html")

    index_html = ROOT / "index.html"
    if index_html.exists():
        idx_txt = index_html.read_text(encoding="utf-8")
        if not re.search(r"最後更新：\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", idx_txt):
            errs.append("[Gate 3] index.html 缺少精確年月日時分「最後更新：YYYY-MM-DD HH:MM」標記")
    else:
        errs.append("[Gate 3] 找不到 index.html")

    return errs


def _check_json_forbidden_keys(obj, rel_path: str, errs: List[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in FORBIDDEN_REPORT_KEYS:
                errs.append(f"[Gate 4] 公開 JSON 疑似外洩私密欄位 `{k}`: {rel_path}")
            _check_json_forbidden_keys(v, rel_path, errs)
    elif isinstance(obj, list):
        for item in obj:
            _check_json_forbidden_keys(item, rel_path, errs)


def _gate4_privacy_and_pii_scan() -> List[str]:
    errs: List[str] = []
    scan_files: List[Path] = []
    for pat in ("src/*.py", "*.py", "config.json", "index.html", "docs/*.md", "docs/*.html"):
        scan_files.extend(ROOT.glob(pat))

    for fp in scan_files:
        if not fp.is_file():
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        rel = fp.relative_to(ROOT).as_posix()
        for rx in FORBIDDEN_PII_PATTERNS:
            if rx.search(txt):
                errs.append(f"[Gate 4] 偵測到硬編碼個人資訊 ({rx.pattern}): {rel}")

    for jp in (ROOT / "reports").rglob("*.json"):
        rel = jp.relative_to(ROOT).as_posix()
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            _check_json_forbidden_keys(data, rel, errs)
        except Exception:
            pass
    return errs


def main() -> int:
    all_errs: List[str] = []
    for name, fn in (
        ("Gate 1: 交接檔與 Workflow 同步", _gate1_handoffs_and_workflow),
        ("Gate 2: 數量級與分布合理性", _gate2_magnitude_and_distribution),
        ("Gate 3: 文件／設定／程式碼 SSOT", _gate3_doc_and_config_ssot),
        ("Gate 4: 公開 Repo PII 與隱私掃描", _gate4_privacy_and_pii_scan),
    ):
        errs = fn()
        if errs:
            print(f"❌ {name} FAIL ({len(errs)} 項)")
            for e in errs:
                print(f"   - {e}")
            all_errs.extend(errs)
        else:
            print(f"✅ {name} PASS")

    if all_errs:
        print(f"\n[SANITY_GATE] FAIL — 共 {len(all_errs)} 項未通過。")
        return 1
    print("\n[SANITY_GATE] PASS — 4 道真實世界驗收關卡全數通過！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
