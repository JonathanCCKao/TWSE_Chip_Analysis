"""
Whale Intent & Ride-Along Detection Engine (Stdlib-Only Single Source of Truth)
==============================================================================
Detects actionable "locked-in whales who haven't pumped/distributed yet" setups
while filtering out passive ETF-rebalance distortions, SPO lock-up traps, and
overextended chase entries.

Three empirical archetypes:
  A. `margin_syndicate_lockup`   (🚗主力借資鎖倉 — 9933 中鼎 prototype):
     Margin spikes sharply, yet top 3-4 pure brokers explain >= 60% of the surge
     with no latest-day dump and retail headcount not surging.
  B. `passive_dump_absorption`   (🚗趁賣壓吃貨 — 2618 長榮航 prototype):
     ETF removal / heavy trust selling absorbed by >= 2 high-purity foreign /
     whale buyers while retail flushes out and price stays near cost.
  C. `silent_high_purity_lockup` (🚗高純度鎖碼 — 6472 保瑞 / 1232 大統益 prototype):
     >= 2 non-day-trader top-3 buyers accumulate at >= 85% purity with no
     trust-vs-foreign clash, non-retail TDCC, and price near 5D cost.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _short_broker_name(name: str) -> str:
    s = str(name or "").strip()
    for prefix in ("台灣", "新加坡商", "香港上海", "美商", "港商", "瑞士商"):
        if s.startswith(prefix):
            s = s[len(prefix):]
    if "-" in s:
        s = s.split("-", 1)[1]
    for suffix in ("證券", "金控", "商業銀行"):
        if s.endswith(suffix) and len(s) > len(suffix) + 1:
            s = s[: -len(suffix)]
    return s.strip() or str(name or "").strip()


def _fmt_price(v: float) -> str:
    if v <= 0:
        return "—"
    return f"{v:.1f}" if v >= 100 else f"{v:.2f}"


def _normalize_buyer(b: Dict[str, Any]) -> Dict[str, Any]:
    name = str(b.get("broker_name") or b.get("name") or "").strip()
    buy = float(b.get("buy_shares") or 0.0)
    sell = float(b.get("sell_shares") or 0.0)
    net = int(round(float(b.get("net_shares") or 0.0)))
    tot = buy + sell
    purity = round((buy / tot) * 100.0, 1) if tot > 0 else (100.0 if net > 0 else 0.0)
    return {
        "broker_name": name,
        "short_name": _short_broker_name(name),
        "buy_shares": int(round(buy)),
        "sell_shares": int(round(sell)),
        "net_shares": net,
        "purity_pct": purity,
    }


def _broker_dumped_latest(
    bname: str,
    net_5d: int,
    daily_ledger_5d: Optional[Dict[str, List[Dict[str, Any]]]],
    top_sellers_1d: Optional[List[Dict[str, Any]]],
    anchor_date: str = "",
) -> bool:
    """Return True if a candidate core broker reversed and dumped heavily on the latest day."""
    if not bname:
        return False
    if daily_ledger_5d and bname in daily_ledger_5d:
        rows = daily_ledger_5d.get(bname) or []
        if rows:
            sorted_rows = sorted(rows, key=lambda r: str(r.get("trade_date") or ""))
            latest_dt = str(sorted_rows[-1].get("trade_date") or "")
            if not anchor_date or not latest_dt or latest_dt >= anchor_date:
                latest_net = int(round(float(sorted_rows[-1].get("net_shares") or 0.0)))
                if latest_net < 0 and abs(latest_net) >= max(100, 0.15 * max(0, net_5d)):
                    return True
                return False
    for s in top_sellers_1d or []:
        sname = str(s.get("broker_name") or s.get("name") or "").strip()
        if sname == bname:
            s_net = abs(int(round(float(s.get("net_shares") or 0.0))))
            if s_net >= max(150, 0.20 * max(0, net_5d)):
                return True
    return False


def _is_day_trader(bname: str, day_traders: Optional[List[str]]) -> bool:
    if not bname or not day_traders:
        return False
    return any(dt and (dt in bname) for dt in day_traders)


def _extract_retail_4w_pct(tdcc_diag: Optional[Dict[str, Any]]) -> Optional[float]:
    if not tdcc_diag:
        return None
    for key in ("u200_cnt_4w_pct", "u10_cnt_4w_pct"):
        val = tdcc_diag.get(key)
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _build_counter_parties(
    top_sellers_5d: Optional[List[Dict[str, Any]]],
    cb_summary: Optional[Dict[str, Any]],
    margin_data: Optional[Dict[str, Any]],
    chip_events: Optional[Dict[str, Any]],
) -> List[str]:
    parties: List[str] = []
    for s in (top_sellers_5d or [])[:4]:
        sname = str(s.get("broker_name") or s.get("name") or "").strip()
        s_net = abs(int(round(float(s.get("net_shares") or 0.0))))
        if sname and s_net >= 500:
            parties.append(f"{sname} 5D -{s_net:,}張")
            if len(parties) >= 2:
                break
    cb = cb_summary or {}
    m = margin_data or {}
    repay_5d = int(cb.get("short_repay_5d") or m.get("short_repay_5d") or 0)
    if cb.get("status_code") == "arbitrage_pressure" or repay_5d >= 300:
        if repay_5d > 0:
            parties.append(f"CB 5D券償 {repay_5d:,}張")
        else:
            parties.append("CB套利壓盤")
    if (chip_events or {}).get("etf_removed_or_exiting"):
        parties.append("ETF剔除過渡賣壓")
    return parties


def _base_empty(
    stock_id: str,
    vwap_5d: float,
    cost_gap_pct: float,
    counter_parties: List[str],
    blocked_reason: str = "",
) -> Dict[str, Any]:
    return {
        "stock_id": str(stock_id),
        "detected": False,
        "archetype": "none",
        "badge": "",
        "title": "",
        "core_buyers": [],
        "total_core_lots": 0,
        "est_value_yi": 0.0,
        "vwap_5d": round(float(vwap_5d or 0.0), 2),
        "cost_gap_pct": cost_gap_pct,
        "defense_price": 0.0,
        "counter_parties": counter_parties,
        "exit_watch_brokers": [],
        "exit_threshold_lots": 0,
        "exit_rule_text": "",
        "line_compact_text": "",
        "prompt_summary": blocked_reason or "無明顯主力鎖倉便車訊號",
        "blocked_reason": blocked_reason,
    }


def detect_whale_intent(
    stock_id: str,
    close: float = 0.0,
    vwap_5d: float = 0.0,
    ma20: float = 0.0,
    top_buyers_5d: Optional[List[Dict[str, Any]]] = None,
    top_sellers_5d: Optional[List[Dict[str, Any]]] = None,
    top_sellers_1d: Optional[List[Dict[str, Any]]] = None,
    margin_data: Optional[Dict[str, Any]] = None,
    inst_data: Optional[Dict[str, Any]] = None,
    tdcc_diag: Optional[Dict[str, Any]] = None,
    etf_distortion: Optional[Dict[str, Any]] = None,
    chip_events: Optional[Dict[str, Any]] = None,
    cb_summary: Optional[Dict[str, Any]] = None,
    daily_ledger_5d: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    day_traders: Optional[List[str]] = None,
    anchor_date: str = "",
) -> Dict[str, Any]:
    """
    Detect actionable whale-intent ride-along setups with explicit anti-trap
    pre-filters and a 4-piece Entry/Exit Kit.
    """
    px = float(close or 0.0)
    v5 = float(vwap_5d or 0.0)
    m20 = float(ma20 or 0.0)
    cost_gap_pct = round((px - v5) / v5 * 100.0, 2) if (px > 0 and v5 > 0) else 0.0

    counter_parties = _build_counter_parties(top_sellers_5d, cb_summary, margin_data, chip_events)

    # Hard exclusion pre-filters (never ride fake passive flows or chase extended rallies)
    if (etf_distortion or {}).get("is_distorted"):
        return _base_empty(
            stock_id, v5, cost_gap_pct, counter_parties,
            blocked_reason="ETF換股被動買盤失真，排除假大戶",
        )
    if ((chip_events or {}).get("spo") or {}).get("is_sell_pressure_guard") or bool((etf_distortion or {}).get("is_spo_arb")):
        return _base_empty(
            stock_id, v5, cost_gap_pct, counter_parties,
            blocked_reason="現增折價賣壓窗，撥券前不搭便車",
        )
    if px > 0 and v5 > 0 and cost_gap_pct > 5.5:
        return _base_empty(
            stock_id, v5, cost_gap_pct, counter_parties,
            blocked_reason=f"現價已偏離主力5D均價 {cost_gap_pct:+.1f}%，勿追高",
        )

    buyers = [_normalize_buyer(b) for b in (top_buyers_5d or [])[:5]]
    buyers = [b for b in buyers if b["broker_name"] and b["net_shares"] > 0]
    if not buyers:
        return _base_empty(stock_id, v5, cost_gap_pct, counter_parties)

    m = margin_data or {}
    margin_5d = int(m.get("margin_diff_5d") or 0)
    inst = inst_data or {}
    foreign_1d = int(inst.get("foreign_buy_net", inst.get("foreign_net")) or 0)
    trust_1d = int(inst.get("investment_trust_net", inst.get("trust_net")) or 0)
    foreign_5d = int(inst.get("foreign_5d") or 0)
    trust_5d = int(inst.get("trust_5d") or 0)
    foreign_streak = int(inst.get("foreign_streak") or 0)

    tdcc = tdcc_diag or {}
    tdcc_tone = str(tdcc.get("tdcc_tone") or "")
    retail_4w_pct = _extract_retail_4w_pct(tdcc)

    top4 = buyers[:4]
    top4_sum = sum(b["net_shares"] for b in top4)

    def _finalize(
        archetype: str,
        badge: str,
        title: str,
        core: List[Dict[str, Any]],
        defense_price: float,
        exit_threshold: int,
        extra_note: str,
    ) -> Dict[str, Any]:
        total_lots = sum(b["net_shares"] for b in core)
        est_yi = round((total_lots * px * 1000.0) / 1e8, 2) if px > 0 else 0.0
        watch_full = [b["broker_name"] for b in core[:2]]
        watch_short = "/".join(b["short_name"] for b in core[:2])
        def_str = _fmt_price(defense_price)
        v5_str = _fmt_price(v5)
        exit_rule = (
            f"守 {def_str} 元；若盤後「{'、'.join(watch_full)}」任一家單日轉賣 ≥ {exit_threshold:,} 張，"
            f"或放量急拉偏離 5D 均價 >+6% 時，優先搶先分批下車。"
        )
        short_badge = badge.replace("🚗", "").strip()
        line_compact = f"🚗 {short_badge}｜成本{v5_str} 守{def_str}｜防{watch_short}轉賣"
        if len(line_compact) > 44:
            line_compact = f"🚗 {short_badge}｜守{def_str}｜防{watch_short}轉賣"
        buyers_str = "、".join(
            f"{b['broker_name']}(+{b['net_shares']:,}張/純度{b['purity_pct']:.0f}%)" for b in core[:3]
        )
        cp_str = "；".join(counter_parties) if counter_parties else "暫無顯著對手盤"
        prompt_summary = (
            f"{badge}（{title}）｜{extra_note}｜主力：{buyers_str}（合計 {total_lots:,}張≈{est_yi:.2f}億）"
            f"｜主力5D均價 {v5_str} 元（現價乖離 {cost_gap_pct:+.1f}%）"
            f"｜防守線 {def_str} 元｜對手盤：{cp_str}｜跳車鬧鐘：{exit_rule}"
        )
        return {
            "stock_id": str(stock_id),
            "detected": True,
            "archetype": archetype,
            "badge": badge,
            "title": title,
            "core_buyers": core[:3],
            "total_core_lots": total_lots,
            "est_value_yi": est_yi,
            "vwap_5d": round(v5, 2),
            "cost_gap_pct": cost_gap_pct,
            "defense_price": round(defense_price, 2),
            "counter_parties": counter_parties,
            "exit_watch_brokers": watch_full,
            "exit_threshold_lots": exit_threshold,
            "exit_rule_text": exit_rule,
            "line_compact_text": line_compact,
            "prompt_summary": prompt_summary,
            "blocked_reason": "",
        }

    # Archetype A: Margin Syndicate Lockup (9933 CTCI prototype)
    if (
        margin_5d >= 500
        and top4_sum >= 0.60 * margin_5d
        and (retail_4w_pct is None or retail_4w_pct <= 2.0)
        and -4.0 <= cost_gap_pct <= 4.5
    ):
        a_core = [
            b for b in top4
            if b["purity_pct"] >= 75.0
            and b["net_shares"] >= 200
            and not _broker_dumped_latest(b["broker_name"], b["net_shares"], daily_ledger_5d, top_sellers_1d, anchor_date=anchor_date)
        ]
        if len(a_core) >= 2:
            anchor = v5 if v5 > 0 else px
            defense_px = round(anchor * 0.982, 2) if anchor > 0 else 0.0
            avg_net = sum(b["net_shares"] for b in a_core[:2]) / min(2, len(a_core))
            exit_th = max(150, int(round(avg_net * 0.15 / 50.0)) * 50)
            ratio_pct = round((top4_sum / margin_5d) * 100.0, 1)
            return _finalize(
                archetype="margin_syndicate_lockup",
                badge="🚗主力借資鎖倉",
                title="特定主力借融資多日鎖倉（尚未倒貨）",
                core=a_core,
                defense_price=defense_px,
                exit_threshold=exit_th,
                extra_note=f"5D融資+{margin_5d:,}張，前{len(top4)}大淨買覆蓋{ratio_pct:.0f}%",
            )

    # Archetype B: Passive Dump Absorption (2618 EVA Air prototype)
    passive_dump = bool(
        (chip_events or {}).get("etf_removed_or_exiting")
        or trust_1d <= -3000
        or trust_5d <= -5000
    )
    active_absorb = bool(foreign_1d >= 2000 or foreign_streak >= 3 or foreign_5d >= 5000)
    if (
        passive_dump
        and active_absorb
        and tdcc_tone != "retail"
        and (retail_4w_pct is None or retail_4w_pct <= 1.0)
        and -5.0 <= cost_gap_pct <= 3.5
    ):
        b_core = [
            b for b in top4
            if b["purity_pct"] >= 70.0
            and b["net_shares"] >= 500
            and not _broker_dumped_latest(b["broker_name"], b["net_shares"], daily_ledger_5d, top_sellers_1d, anchor_date=anchor_date)
        ]
        b_sum = sum(b["net_shares"] for b in b_core)
        if len(b_core) >= 2 and b_sum >= 3000:
            if m20 > 0 and (px <= 0 or m20 <= px * 1.01):
                defense_px = round(m20, 2)
            else:
                anchor = v5 if v5 > 0 else px
                defense_px = round(anchor * 0.98, 2) if anchor > 0 else 0.0
            avg_net = sum(b["net_shares"] for b in b_core[:2]) / min(2, len(b_core))
            exit_th = max(500, int(round(avg_net * 0.15 / 100.0)) * 100)
            return _finalize(
                archetype="passive_dump_absorption",
                badge="🚗趁賣壓吃貨",
                title="外資／主力趁被動賣壓整批吃貨",
                core=b_core,
                defense_price=defense_px,
                exit_threshold=exit_th,
                extra_note=f"投信/ETF賣壓對沖下，外資逆勢承接(1D {foreign_1d:+,}/連{foreign_streak}日)",
            )

    # Archetype C: Silent High-Purity Lockup (6472 / 1232 prototype)
    trust_foreign_clash = (
        (trust_1d >= 3000 and foreign_1d <= -2000)
        or (trust_5d >= 5000 and foreign_5d <= -2000)
    )
    if (
        not trust_foreign_clash
        and tdcc_tone != "retail"
        and -4.0 <= cost_gap_pct <= 3.5
    ):
        top3_clean = [b for b in buyers[:3] if not _is_day_trader(b["broker_name"], day_traders)]
        c_core = [
            b for b in top3_clean
            if b["purity_pct"] >= 85.0
            and b["net_shares"] >= 80
            and not _broker_dumped_latest(b["broker_name"], b["net_shares"], daily_ledger_5d, top_sellers_1d, anchor_date=anchor_date)
        ]
        c_lots = sum(b["net_shares"] for b in c_core)
        c_val = c_lots * px * 1000.0 if px > 0 else 0.0
        if len(c_core) >= 2 and (c_lots >= 400 or c_val >= 40_000_000.0):
            anchor = v5 if v5 > 0 else px
            defense_px = round(anchor * 0.975, 2) if anchor > 0 else 0.0
            avg_net = sum(b["net_shares"] for b in c_core[:2]) / min(2, len(c_core))
            exit_th = max(100, int(round(avg_net * 0.20 / 50.0)) * 50)
            return _finalize(
                archetype="silent_high_purity_lockup",
                badge="🚗高純度鎖碼",
                title="多路高純度主力靜默純吸（尚未噴出）",
                core=c_core,
                defense_price=defense_px,
                exit_threshold=exit_th,
                extra_note=f"前3大純買超主力無明顯對作，純度 ≥85%",
            )

    return _base_empty(stock_id, v5, cost_gap_pct, counter_parties)
