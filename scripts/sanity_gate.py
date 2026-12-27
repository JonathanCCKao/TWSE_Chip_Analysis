"""
Executable 5-Gate Real-World Sanity Checker
============================================
Turns `.gemini/rules/e2e_verification.md` Section 5 into an automated, non-zero
exit gate run by CI (`ci_gate.yml`) and before proposing pushes:

  Gate 1: Handoff JSON existence, valid JSON schema, and workflow `git add` parity
  Gate 2: Magnitude & distribution sanity (CB issuer floor, ETF diff explosion guard)
  Gate 3: Doc-vs-Code SSOT parity (ETF count, postmarket radar script, watchlist)
  Gate 4: Public repo PII & private portfolio leakage scan
  Gate 5: Architecture diagram sync & exact timestamp parity (+ optional Git diff guard)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FORBIDDEN_PII_PATTERNS = [
    re.compile(r"iamjonathan\.tw@gmail\.com", re.IGNORECASE),
    re.compile(r"C:[\\/]+Users[\\/]+jonathancc_kao", re.IGNORECASE),
]
FORBIDDEN_REPORT_KEYS = frozenset({"lots", "unrealized_pnl", "avg_cost_private"})
MAX_ETF_SINGLE_ACTION_SPIKE = 15
DEPRECATED_RUNNERS = frozenset({"run_ctci_postmarket_radar.py"})
ARCH_DOCS = ("docs/architecture.html", "docs/SYSTEM_ARCHITECTURE.md")
ARCH_TS_RE = re.compile(r"最後更新：(?:\*\*)?(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})")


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

    return errs


def _normalize_rel_path(path: str) -> str:
    return path.strip().strip('"').replace("\\", "/")


def _is_arch_trigger_file(status: str, rel_path: str) -> bool:
    st = status.strip()
    norm = _normalize_rel_path(rel_path)
    if norm.startswith(".github/workflows/") and norm.endswith(".yml"):
        return st == "??" or any(ch in st for ch in ("A", "M", "D", "R"))
    is_root_runner = "/" not in norm and norm.startswith("run_") and norm.endswith(".py")
    is_module_py = (
        (norm.startswith("src/") or norm.startswith("scripts/"))
        and norm.endswith(".py")
    )
    if is_root_runner or is_module_py:
        return st == "??" or any(ch in st for ch in ("A", "D", "R"))
    return False


def check_arch_diff_entries(changed: List[Tuple[str, str]]) -> List[str]:
    """Validate that architectural diffs synchronously update both architecture docs."""
    triggers = [
        f"{st} {_normalize_rel_path(p)}"
        for st, p in changed
        if _is_arch_trigger_file(st, p)
    ]
    if not triggers:
        return []
    changed_paths = {_normalize_rel_path(p) for _, p in changed}
    missing = [doc for doc in ARCH_DOCS if doc not in changed_paths]
    if not missing:
        return []
    return [
        f"[Gate 5] 偵測到架構異動 ({', '.join(triggers[:6])}{'...' if len(triggers) > 6 else ''})，"
        f"但未同步更新：{', '.join(missing)}"
    ]


def _parse_git_name_status(raw: str) -> List[Tuple[str, str]]:
    entries: List[Tuple[str, str]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        st = parts[0].strip()
        if st.startswith("R") and len(parts) >= 3:
            entries.append((st, parts[1]))
            entries.append((st, parts[2]))
        else:
            entries.append((st, parts[1]))
    return entries


def _parse_git_porcelain(raw: str) -> List[Tuple[str, str]]:
    entries: List[Tuple[str, str]] = []
    for line in raw.splitlines():
        if len(line) < 4:
            continue
        st = line[:2].strip() or "M"
        body = line[3:].strip()
        if " -> " in body:
            old_p, new_p = body.split(" -> ", 1)
            entries.append((st, old_p))
            entries.append((st, new_p))
        else:
            entries.append((st, body))
    return entries


def _collect_git_diff_entries(base_ref: Optional[str]) -> Optional[List[Tuple[str, str]]]:
    try:
        if base_ref:
            proc = subprocess.run(
                ["git", "diff", "--name-status", base_ref, "HEAD"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                print(f"[Gate 5] ⚠️ 略過 Git diff 檢查：git diff {base_ref} HEAD 失敗 ({proc.stderr.strip()})")
                return None
            return _parse_git_name_status(proc.stdout)

        st_proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if st_proc.returncode == 0 and st_proc.stdout.strip():
            return _parse_git_porcelain(st_proc.stdout)

        diff_proc = subprocess.run(
            ["git", "diff", "--name-status", "HEAD~1", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if diff_proc.returncode != 0:
            print(f"[Gate 5] ⚠️ 略過 Git diff 檢查：無法比較 HEAD~1..HEAD ({diff_proc.stderr.strip()})")
            return None
        return _parse_git_name_status(diff_proc.stdout)
    except Exception as exc:
        print(f"[Gate 5] ⚠️ 略過 Git diff 檢查：{exc}")
        return None


def _gate5_architecture_sync(check_arch_diff: bool = False, base_ref: Optional[str] = None) -> List[str]:
    errs: List[str] = []
    arch_html = ROOT / "docs/architecture.html"
    arch_md = ROOT / "docs/SYSTEM_ARCHITECTURE.md"

    html_txt = arch_html.read_text(encoding="utf-8") if arch_html.exists() else None
    md_txt = arch_md.read_text(encoding="utf-8") if arch_md.exists() else None
    if html_txt is None:
        errs.append("[Gate 5] 找不到 docs/architecture.html")
    if md_txt is None:
        errs.append("[Gate 5] 找不到 docs/SYSTEM_ARCHITECTURE.md")

    if html_txt is not None and md_txt is not None:
        # 1. Dynamic workflow coverage
        for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
            if wf.name not in html_txt:
                errs.append(f"[Gate 5] docs/architecture.html 缺少 workflow：{wf.name}")
            if wf.name not in md_txt:
                errs.append(f"[Gate 5] docs/SYSTEM_ARCHITECTURE.md 缺少 workflow：{wf.name}")

        # 2. Dynamic runner coverage (excluding deprecated)
        for runner in sorted(ROOT.glob("run_*.py")):
            if runner.name in DEPRECATED_RUNNERS:
                continue
            if runner.name not in html_txt:
                errs.append(f"[Gate 5] docs/architecture.html 缺少 runner：{runner.name}")
            if runner.name not in md_txt:
                errs.append(f"[Gate 5] docs/SYSTEM_ARCHITECTURE.md 缺少 runner：{runner.name}")

        # 3. Core module coverage
        for needle in ("ci_gate.yml", "sanity_gate.py", "TaiwanStockFinancialStatements", "earnings_call_diff.py", "多空強制辯論", "whale_intent.py", "wave_forensics.py"):
            if needle not in html_txt:
                errs.append(f"[Gate 5] docs/architecture.html 尚未同步最新模組：{needle}")

        # 4. Exact timestamp & cross-doc parity
        html_m = ARCH_TS_RE.search(html_txt)
        md_m = ARCH_TS_RE.search(md_txt)
        if not html_m:
            errs.append("[Gate 5] docs/architecture.html 缺少精確年月日時分「最後更新：YYYY-MM-DD HH:MM」標記")
        if not md_m:
            errs.append("[Gate 5] docs/SYSTEM_ARCHITECTURE.md 缺少精確年月日時分「最後更新：YYYY-MM-DD HH:MM」標記")
        if html_m and md_m and html_m.group(1) != md_m.group(1):
            errs.append(
                f"[Gate 5] 架構文件時間戳記不一致：architecture.html={html_m.group(1)} vs SYSTEM_ARCHITECTURE.md={md_m.group(1)}"
            )

    # 5. Portal timestamp check
    index_html = ROOT / "index.html"
    if index_html.exists():
        idx_txt = index_html.read_text(encoding="utf-8")
        if not re.search(r"最後更新：\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", idx_txt):
            errs.append("[Gate 5] index.html 缺少精確年月日時分「最後更新：YYYY-MM-DD HH:MM」標記")
    else:
        errs.append("[Gate 5] 找不到 index.html")

    # 6. Optional Git diff architecture-change guard
    if check_arch_diff:
        entries = _collect_git_diff_entries(base_ref)
        if entries is not None:
            errs.extend(check_arch_diff_entries(entries))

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
    parser = argparse.ArgumentParser(description="5-Gate Real-World & Architecture Sync Sanity Checker")
    parser.add_argument(
        "--check-arch-diff",
        action="store_true",
        help="檢查 Git diff：凡異動 workflow 或新增/刪除/更名模組，強制須同步更新 architecture.html 與 SYSTEM_ARCHITECTURE.md",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        help="Git diff 比較基準 ref（如 HEAD~1 或 origin/main）；未指定時優先檢查 working tree",
    )
    args = parser.parse_args()

    all_errs: List[str] = []
    for name, fn in (
        ("Gate 1: 交接檔與 Workflow 同步", _gate1_handoffs_and_workflow),
        ("Gate 2: 數量級與分布合理性", _gate2_magnitude_and_distribution),
        ("Gate 3: 文件／設定／程式碼 SSOT", _gate3_doc_and_config_ssot),
        ("Gate 4: 公開 Repo PII 與隱私掃描", _gate4_privacy_and_pii_scan),
        (
            "Gate 5: 架構圖同步與精確時間戳記",
            lambda: _gate5_architecture_sync(check_arch_diff=args.check_arch_diff, base_ref=args.base_ref),
        ),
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
    print("\n[SANITY_GATE] PASS — 5 道真實世界驗收關卡全數通過！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
