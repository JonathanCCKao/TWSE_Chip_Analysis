"""
Low-Price Steady Swing DNA & 60D Box Range Profile (SSOT, Stdlib-Only)
======================================================================
Strictly stdlib-only so lightweight cloud workflows (`intraday_line_alert.yml`
without pandas/numpy/yfinance) can share the exact same rules as Strategy 1/2/3.

Defines:
- Steady Low-Price Swing DNA (`🛡️低價穩健`):
    * price <= 100 NTD (sweet spot: 20 ~ 80 NTD)
    * 60D average daily amplitude <= 3.5%
    * day-trade ratio < 40%
    * no CB arbitrage pressure / danger CB, no ETF distortion / SPO sell guard
    * stable TDCC major holders (`solid` / `turning`) OR consecutive institutional buying
    * NO paid-in capital cap limit (includes large/mid-cap steady leaders like 2618 長榮航)
- 60D Box Range Profile (`🔁箱型`):
    * box high/low, position %, avg 60D amplitude, buy/sell zone bands
    * chip-aware guard: breakdown below box or bottom with weak chip/CB arb -> ⚠️破箱防接刀
- Dual-track recommendation picker:
    * 1 `🛡️低價穩健` (preferred) + 1 `🚀小股本爆發` (cap <= 35億), auto-backfilling missing track
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence

STEADY_PRICE_MAX = 100.0
STEADY_PRICE_SWEET_MIN = 20.0
STEADY_PRICE_SWEET_MAX = 80.0
STEADY_AVG_AMP_MAX = 3.5
STEADY_DAYTRADE_MAX = 40.0

STYLE_STEADY = "steady_low_price"
STYLE_SMALLCAP = "smallcap_momentum"
STYLE_GENERAL = "general"

STYLE_BADGE_MAP: Dict[str, str] = {
    STYLE_STEADY: "🛡️低價穩健",
    STYLE_SMALLCAP: "🚀小股本爆發",
    STYLE_GENERAL: "",
}


def fmt_range_price(val: float) -> str:
    """Format stock price preserving 0.05 tick precision below 100 NTD."""
    v = float(val or 0.0)
    if v <= 0:
        return "—"
    if v < 100.0:
        return f"{v:.2f}"
    return f"{v:.1f}"


def compute_60d_range_profile(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    ma20: float = 0.0,
    ma60: float = 0.0,
    chip_weak: bool = False,
    cb_arb: bool = False,
) -> Dict[str, Any]:
    """Compute 60-day box range, amplitude, position %, and chip-guarded zone label."""
    valid_h: List[float] = []
    valid_l: List[float] = []
    valid_c: List[float] = []
    n = min(len(highs or ()), len(lows or ()), len(closes or ()))
    for i in range(n):
        try:
            h = float(highs[i])
            lo = float(lows[i])
            c = float(closes[i])
        except (TypeError, ValueError):
            continue
        if h > 0 and lo > 0 and c > 0 and h >= lo:
            valid_h.append(h)
            valid_l.append(lo)
            valid_c.append(c)

    if len(valid_c) < 20:
        return {"available": False, "days": len(valid_c)}

    w_h = valid_h[-60:]
    w_l = valid_l[-60:]
    w_c = valid_c[-60:]
    days = len(w_c)

    amps: List[float] = []
    for i in range(days):
        base = w_c[i - 1] if i > 0 and w_c[i - 1] > 0 else w_c[i]
        if base > 0:
            amps.append((w_h[i] - w_l[i]) / base * 100.0)
    avg_amp_60d = round(sum(amps) / len(amps), 2) if amps else 0.0

    box_high = round(max(w_h), 2)
    box_low = round(min(w_l), 2)
    price = round(w_c[-1], 2)
    span = box_high - box_low
    if span <= 0:
        pos_pct = 50.0
    else:
        pos_pct = round(max(0.0, min(100.0, (price - box_low) / span * 100.0)), 1)

    buy_zone_low = box_low
    buy_zone_high = round(box_low + span * 0.30, 2)
    sell_zone_low = round(box_low + span * 0.75, 2)
    sell_zone_high = box_high

    ma20_f = float(ma20 or 0.0)
    ma60_f = float(ma60 or 0.0)
    near_ma20_support = bool(
        ma20_f > 0
        and ma60_f > 0
        and price >= ma60_f * 0.99
        and abs(price - ma20_f) / ma20_f <= 0.015
        and pos_pct <= 40.0
        and not chip_weak
        and not cb_arb
    )

    prior_box_low = round(min(w_l[:-1]), 2) if len(w_l) >= 2 else box_low
    if price < prior_box_low * 0.995 or (pos_pct <= 20.0 and (chip_weak or cb_arb)):
        zone_code = "breakdown_caution"
        zone_label = "⚠️破箱防接刀"
        zone_tone = "danger"
    elif pos_pct <= 30.0 or near_ma20_support:
        zone_code = "buy_zone"
        zone_label = "🟢下緣低接區"
        zone_tone = "bull"
    elif pos_pct >= 75.0:
        zone_code = "sell_zone"
        zone_label = "🔴上緣獲利區"
        zone_tone = "warn"
    else:
        zone_code = "mid_zone"
        zone_label = "🟡中段續抱區"
        zone_tone = "neutral"

    line_compact_text = (
        f"🔁箱型 {fmt_range_price(box_low)}~{fmt_range_price(box_high)}"
        f"(位階{pos_pct:.0f}%)｜{zone_label}"
    )

    return {
        "available": True,
        "days": days,
        "price": price,
        "box_high_60d": box_high,
        "box_low_60d": box_low,
        "pos_pct": pos_pct,
        "avg_amp_60d": avg_amp_60d,
        "buy_zone_low": buy_zone_low,
        "buy_zone_high": buy_zone_high,
        "sell_zone_low": sell_zone_low,
        "sell_zone_high": sell_zone_high,
        "ma20": round(ma20_f, 2),
        "ma60": round(ma60_f, 2),
        "chip_weak": bool(chip_weak),
        "cb_arb": bool(cb_arb),
        "zone_code": zone_code,
        "zone_label": zone_label,
        "zone_tone": zone_tone,
        "line_compact_text": line_compact_text,
    }


def classify_steady_low_price_dna(
    price: float,
    avg_amp_60d: Optional[float] = None,
    dt_ratio: Optional[float] = None,
    cb_status_code: str = "",
    cb_tone: str = "",
    etf_distorted: bool = False,
    spo_guard: bool = False,
    tdcc_tone: str = "",
    inst_bullish: bool = False,
    cap_yi: float = 0.0,
) -> Dict[str, Any]:
    """Classify whether a stock matches the `🛡️低價穩健` swing DNA (unlimited market cap)."""
    p = float(price or 0.0)
    price_ok = 0.0 < p <= STEADY_PRICE_MAX
    amp_ok = (avg_amp_60d is None) or (float(avg_amp_60d) <= STEADY_AVG_AMP_MAX)
    dt_ok = (dt_ratio is None) or (float(dt_ratio) < STEADY_DAYTRADE_MAX)
    cb_ok = (str(cb_status_code or "") != "arbitrage_pressure") and (str(cb_tone or "") != "danger")
    event_ok = (not bool(etf_distorted)) and (not bool(spo_guard))
    chip_ok = (str(tdcc_tone or "") in ("solid", "turning")) or bool(inst_bullish)

    is_steady = bool(price_ok and amp_ok and dt_ok and cb_ok and event_ok and chip_ok)

    steady_bonus = 0.0
    if is_steady:
        if STEADY_PRICE_SWEET_MIN <= p <= STEADY_PRICE_SWEET_MAX:
            steady_bonus += 6.0
        else:
            steady_bonus += 3.0
        if avg_amp_60d is not None and float(avg_amp_60d) <= 2.5:
            steady_bonus += 3.0

    cap = float(cap_yi or 0.0)
    if is_steady:
        style_track = STYLE_STEADY
    elif 0.0 < cap <= 35.0:
        style_track = STYLE_SMALLCAP
    else:
        style_track = STYLE_GENERAL

    return {
        "is_steady_low_price": is_steady,
        "steady_bonus": round(steady_bonus, 1),
        "style_track": style_track,
        "style_badge": STYLE_BADGE_MAP[style_track],
        "checks": {
            "price_ok": price_ok,
            "amp_ok": amp_ok,
            "dt_ok": dt_ok,
            "cb_ok": cb_ok,
            "event_ok": event_ok,
            "chip_ok": chip_ok,
        },
    }


def pick_dual_track_top(
    candidates: Sequence[Dict[str, Any]],
    limit: int = 2,
    prefer_cap_yi: float = 35.0,
    rank_key: Optional[Callable[[Dict[str, Any]], Any]] = None,
    id_key: str = "stock_id",
) -> List[Dict[str, Any]]:
    """Pick top N candidates in dual-track order: 1 `🛡️低價穩健` + 1 `🚀小股本爆發`, auto-backfilling."""
    if limit <= 0 or not candidates:
        return []

    def _get_id(x: Dict[str, Any]) -> str:
        return str(x.get(id_key) or x.get("stock_id") or x.get("sid") or "").strip()

    def _is_steady(x: Dict[str, Any]) -> bool:
        return bool(x.get("is_steady_low_price") or x.get("style_track") == STYLE_STEADY)

    def _is_smallcap(x: Dict[str, Any]) -> bool:
        try:
            cap = float(x.get("cap_yi") or 0.0)
        except (TypeError, ValueError):
            cap = 0.0
        return 0.0 < cap <= prefer_cap_yi

    ordered = sorted(
        [c for c in candidates if isinstance(c, dict) and _get_id(c)],
        key=rank_key if rank_key is not None else (lambda x: -float(x.get("score") or 0.0)),
    )

    selected: List[Dict[str, Any]] = []
    seen = set()

    def _take_first(pred: Callable[[Dict[str, Any]], bool]) -> None:
        if len(selected) >= limit:
            return
        for item in ordered:
            sid = _get_id(item)
            if sid in seen:
                continue
            if pred(item):
                selected.append(item)
                seen.add(sid)
                return

    if limit == 1:
        _take_first(_is_steady)
        _take_first(_is_smallcap)
        _take_first(lambda _: True)
        return selected

    # Track 1: 1 steady low-price swing pick preferred
    _take_first(_is_steady)
    # Track 2: 1 smallcap momentum pick preferred (excluding already chosen)
    _take_first(lambda x: _is_smallcap(x) and not _is_steady(x))
    if len(selected) < limit:
        _take_first(_is_smallcap)
    # Auto-backfill remaining slots from ordered pool
    for item in ordered:
        if len(selected) >= limit:
            break
        sid = _get_id(item)
        if sid not in seen:
            selected.append(item)
            seen.add(sid)
    return selected
