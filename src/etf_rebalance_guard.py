"""
ETF Passive Rebalance Distortion & SPO-Arbitrage Guard (Single Source of Truth)
=============================================================================
Prevents misclassifying passive ETF rebalancing / index-addition buying or
non-CB secondary public offering (SPO) lock-up shorting as genuine institutional
accumulation or short-squeeze setups.

Empirically calibrated on 9 TWSE/TPEx benchmarks (2026-12-24):
- True distortion (3/3 caught): 3706 神達, 3260 威剛, 2548 華固
- Clean / non-distorted (6/6 zero false positives): 3005 神基, 1232 大統益,
  6670 復盛應用, 9939 宏全, 1319 東陽, 9933 中鼎
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

_HIGH_DIV_REBALANCE_MONTHS = frozenset({5, 6, 11, 12})


def _extract_tdcc_deltas(tdcc_hist: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Compute 1W/2W >200 ratio & holder-count deltas from sorted ascending TDCC history."""
    out = {"o200_1w": 0.0, "o200_2w": 0.0, "cnt_1w": 0, "cnt_2w": 0, "has_tdcc": False}
    if not tdcc_hist or len(tdcc_hist) < 2:
        return out
    last = tdcc_hist[-1]
    prev1 = tdcc_hist[-2]
    r_last = last.get("over_200_ratio")
    r_p1 = prev1.get("over_200_ratio")
    c_last = last.get("over_200_count")
    c_p1 = prev1.get("over_200_count")
    if r_last is not None and r_p1 is not None:
        out["o200_1w"] = round(float(r_last) - float(r_p1), 2)
        out["has_tdcc"] = True
    if c_last is not None and c_p1 is not None:
        out["cnt_1w"] = int(c_last) - int(c_p1)
    if len(tdcc_hist) >= 3:
        prev2 = tdcc_hist[-3]
        if r_last is not None and prev2.get("over_200_ratio") is not None:
            out["o200_2w"] = round(float(r_last) - float(prev2.get("over_200_ratio")), 2)
        if c_last is not None and prev2.get("over_200_count") is not None:
            out["cnt_2w"] = int(c_last) - int(prev2.get("over_200_count"))
    return out


def _parse_month(ref_date: Optional[str]) -> Optional[int]:
    if not ref_date:
        return None
    s = str(ref_date).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).month
        except ValueError:
            continue
    return None


def evaluate_etf_rebalance_distortion(
    stock_id: str,
    tdcc_hist: Optional[List[Dict[str, Any]]] = None,
    inst_data: Optional[Dict[str, Any]] = None,
    margin_data: Optional[Dict[str, Any]] = None,
    has_cb: bool = False,
    ref_date: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Detect ETF passive-buying distortion via two orthogonal fingerprints:
      1. Single-bucket absorption divergence (`bucket_divergence`):
         >200 ratio jumps while >200 holder count drops sharply (1 ETF absorbs many mid-holders).
      2. Trust-vs-Foreign clash (`inst_clash` / `extreme_clash`):
         Domestic investment trust (ETF proxy) buys heavily while foreign investors dump.
    """
    td = _extract_tdcc_deltas(tdcc_hist)
    inst = inst_data or {}
    trust_5d = int(inst.get("trust_5d") or 0)
    foreign_5d = int(inst.get("foreign_5d") or 0)

    o1w, o2w = float(td["o200_1w"]), float(td["o200_2w"])
    c1w, c2w = int(td["cnt_1w"]), int(td["cnt_2w"])

    bucket_divergence = (
        (o1w >= 0.60 and c1w <= -5)
        or (o2w >= 1.00 and c2w <= -8)
    )
    inst_clash = (
        trust_5d >= 3000
        and foreign_5d <= -2000
        and abs(foreign_5d) >= 0.25 * trust_5d
    )
    extreme_clash = (
        trust_5d >= 10000
        and foreign_5d <= -5000
        and abs(foreign_5d) >= 0.25 * trust_5d
    )

    m = margin_data or {}
    raw_m5 = m.get("margin_diff_5d")
    m_5d = int((m.get("margin_diff") if raw_m5 is None else raw_m5) or 0)
    raw_s5 = m.get("short_diff_5d")
    s_5d = int((m.get("short_diff") if raw_s5 is None else raw_s5) or 0)
    sm_ratio = float(m.get("short_margin_ratio") or 0.0)
    is_spo_arb = bool(not has_cb and m_5d <= -500 and s_5d >= 1000 and sm_ratio >= 15.0)

    month = _parse_month(ref_date or (inst.get("iso_date") if isinstance(inst, dict) else None))
    season_note = "正值高息 ETF 定審換股季" if (month in _HIGH_DIV_REBALANCE_MONTHS) else ""

    if (bucket_divergence and inst_clash) or extreme_clash:
        level = "high"
        is_distorted = True
        tag = "⚠️ETF換股失真"
        score_penalty = -18.0
        parts: List[str] = []
        if trust_5d or foreign_5d:
            parts.append(f"投信5D {trust_5d:+,}張 vs 外資 {foreign_5d:+,}張")
        if bucket_divergence:
            if o1w >= 0.60 and c1w <= -5:
                parts.append(f"大戶比例{o1w:+.2f}%但人數{c1w:+d}人")
            else:
                parts.append(f"大戶比例2W {o2w:+.2f}%但人數2W {c2w:+d}人")
        if is_spo_arb:
            parts.append(f"另現無CB現增鎖價(資5D {m_5d:+,}/券5D {s_5d:+,}/券資比{sm_ratio:.1f}%)")
        reason = "；".join(parts) + "，屬ETF單一帳戶被動吃貨，嚴禁誤判為主力鎖碼"
    elif (trust_5d >= 5000 and foreign_5d < 0) or (o1w >= 0.80 and c1w <= -6):
        level = "watch"
        is_distorted = False
        tag = "📌投信/ETF主導買盤"
        score_penalty = -4.0
        parts = []
        if trust_5d >= 5000:
            parts.append(f"投信5D {trust_5d:+,}張(外資 {foreign_5d:+,}張)")
        if o1w >= 0.80 and c1w <= -6:
            parts.append(f"大戶比例{o1w:+.2f}%/人數{c1w:+d}人")
        reason = "；".join(parts) + "，留意投信/ETF被動買盤結束後量縮震盪"
    else:
        level = "none"
        is_distorted = False
        tag = ""
        score_penalty = 0.0
        reason = ""

    return {
        "stock_id": str(stock_id),
        "level": level,
        "is_distorted": is_distorted,
        "is_spo_arb": is_spo_arb,
        "tag": tag,
        "score_penalty": score_penalty,
        "reason": reason,
        "season_note": season_note,
        "trust_5d": trust_5d,
        "foreign_5d": foreign_5d,
        "o200_1w": o1w,
        "o200_2w": o2w,
        "cnt_1w": c1w,
        "cnt_2w": c2w,
        "bucket_divergence": bucket_divergence,
        "inst_clash": inst_clash,
    }
