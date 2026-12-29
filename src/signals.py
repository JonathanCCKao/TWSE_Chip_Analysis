"""
統一判讀模組 (Single Source of Truth)

所有「法人態度 / 籌碼沉澱 / 量能 / 均線型態 / 股價位階 / 價格格式」的判讀邏輯集中於此，
quant (宏觀訊號)、reporter (本地備援文字、HTML 看板、Gemini prompt) 一律讀取 derive_signals() 的結果，
避免同一份報告中不同區塊互相矛盾。
"""
import math
import statistics
from typing import Any, Dict, List, Optional

# 預設門檻 (可由 config.json 的 "thresholds" 覆寫)
DEFAULT_THRESHOLDS: Dict[str, float] = {
    # 法人/融資「顯著」門檻：取 max(絕對張數, 佔當日成交量 %)，避免小型股與權值股套用同一套絕對值
    "inst_min_lots": 100,
    "inst_vol_pct": 5.0,
    "margin_min_lots": 50,
    "margin_vol_pct": 2.0,
    "sbl_min_lots": 30,
    "sbl_vol_pct": 1.5,
    # 量能
    "vol_surge_ratio": 1.3,
    # 高檔區判定：現價 >= 20MA 且 (距 60 日高點 <= X% 或 60 日主力成本乖離 >= Y%)
    "high_zone_from_high_pct": 10.0,
    "high_zone_bias60_pct": 8.0,
    # 分點行為
    "day_trader_ratio": 5.0,
    "ignition_day_trader_ratio": 15.0,
    "fake_foreign_ratio": 4.0,
    "swing_lock_net_conc": 3.0,
    "trust_buy_lots": 200,
}

_THRESHOLD_ALIASES = {
    "inst_strong_net_min": ("inst_min_lots", False),
    "inst_strong_vol_pct": ("inst_vol_pct", True),
    "margin_notable_min": ("margin_min_lots", False),
    "margin_notable_vol_pct": ("margin_vol_pct", True),
    "day_trader_ratio_min": ("day_trader_ratio", False),
}


def merge_thresholds(custom: Optional[Dict[str, Any]]) -> Dict[str, float]:
    th = dict(DEFAULT_THRESHOLDS)
    if custom:
        for k, v in custom.items():
            if k in th:
                th[k] = v
            elif k in _THRESHOLD_ALIASES:
                target_k, is_pct_ratio = _THRESHOLD_ALIASES[k]
                try:
                    fv = float(v)
                    if is_pct_ratio and 0 < fv <= 1.0:
                        fv = round(fv * 100.0, 4)
                    th[target_k] = fv
                except Exception:
                    continue
    return th


def _valid(x: Any) -> bool:
    return isinstance(x, (int, float)) and not (isinstance(x, float) and math.isnan(x))


def fmt_price(x: Any) -> str:
    """交易所價格格式：251 / 314.5 / 121.25；無效值顯示「—」"""
    if not _valid(x) or x <= 0:
        return "—"
    if float(x) == int(x):
        return f"{int(x)}"
    return f"{x:.2f}".rstrip("0").rstrip(".")


def _big(value: float, vol_lots: float, min_lots: float, pct: float) -> bool:
    if vol_lots and vol_lots > 0:
        effective_min = min(min_lots, max(15.0, vol_lots * pct * 2.0 / 100.0))
        limit = max(effective_min, vol_lots * pct / 100.0)
    else:
        limit = min_lots
    return abs(value or 0) >= limit


def classify_institutional(inst: Dict[str, Any], vol_lots: float, th: Dict[str, float]) -> Dict[str, str]:
    if not inst:
        return {"code": "na", "tier": "neutral", "label": "法人資料缺漏", "desc": "法人資料缺漏", "tone": "neutral"}
    f, t, d = inst.get("foreign_buy_net", 0), inst.get("investment_trust_net", 0), inst.get("dealer_net", 0)
    total = inst.get("institutional_total_net", 0)
    if not _big(total, vol_lots, th["inst_min_lots"], th["inst_vol_pct"]):
        lbl = "三大法人買賣互見，態度偏向中性觀望"
        return {"code": "neutral", "tier": "neutral", "label": "中性觀望", "desc": lbl, "tone": "neutral"}
    side = "買超" if total > 0 else "賣超"
    tier = "strong_buy" if total > 0 else "strong_sell"
    signs = {(1 if v > 0 else -1) for v in (f, t, d) if v != 0}
    if len(signs) == 1:
        desc = f"三大法人同步{side}，{'多方推升力道強勁' if total > 0 else '短線賣壓沉重'}"
        short_lbl = f"🏛️三大法人同步{side}"
    else:
        dom = max((("外資", f), ("投信", t), ("自營商", d)), key=lambda kv: abs(kv[1]))[0]
        desc = f"法人合計{side}（由{dom}主導，三大法人方向分歧）"
        short_lbl = f"🏛️{dom}主導{side}"
    return {
        "code": "buy" if total > 0 else "sell",
        "tier": tier,
        "label": short_lbl,
        "desc": desc,
        "tone": "bull" if total > 0 else "bear",
    }


def classify_sediment(inst_net: float, margin_diff: float, vol_lots: float, th: Dict[str, float],
                      has_inst: bool = True, has_margin: bool = True) -> Dict[str, str]:
    """法人 × 融資 四象限判讀"""
    if not has_margin:
        return {"code": "na", "label": "資料缺漏", "desc": "融資資料缺漏", "short": "資料缺漏", "tone": "neutral"}
    inst_big = has_inst and _big(inst_net, vol_lots, th["inst_min_lots"], th["inst_vol_pct"])
    m_big = _big(margin_diff, vol_lots, th["margin_min_lots"], th["margin_vol_pct"])
    if inst_big and inst_net > 0:
        if margin_diff < 0:
            desc = "散戶融資退場、法人買超承接（籌碼趨於沉澱）"
            return {"code": "sediment", "label": "🔥籌碼沉澱", "desc": desc, "short": "🔥籌碼沉澱", "tone": "bull"}
        if m_big:
            desc = "法人與融資同步加碼（多方追價積極，惟須留意短線浮額增加）"
            return {"code": "chase", "label": "⚡多方追價", "desc": desc, "short": "⚡多方追價", "tone": "neutral"}
        desc = "法人買超主導、融資水位持平（籌碼結構偏多安定）"
        return {"code": "inst_lead", "label": "🏛️法人主導", "desc": desc, "short": "🏛️法人主導", "tone": "bull"}
    if inst_big and inst_net < 0:
        if margin_diff > 0 and m_big:
            desc = "法人賣超調節、散戶融資逆勢承接（浮額沉重，短線需高度警戒）"
            return {"code": "dump", "label": "🚨浮額沉重", "desc": desc, "short": "🚨浮額沉重", "tone": "bear"}
        if margin_diff < 0:
            desc = "法人與融資同步撤出（多殺多或停損賣壓宣洩，非散戶接刀）"
            return {"code": "exit", "label": "📉同步撤出", "desc": desc, "short": "📉同步撤出", "tone": "bear"}
        desc = "法人賣超調節、融資變化不大（短線受法人調節賣壓影響）"
        return {"code": "inst_sell", "label": "⚠️法人調節", "desc": desc, "short": "⚠️法人調節", "tone": "bear"}
    if m_big and margin_diff > 0:
        desc = "法人態度中性、散戶融資主動加碼（短線散戶追價意願較高）"
        return {"code": "retail_in", "label": "⚠️散戶追價", "desc": desc, "short": "⚠️散戶追價", "tone": "neutral"}
    if m_big and margin_diff < 0:
        desc = "法人態度中性、散戶融資主動退場（浮額清洗，籌碼稍趨乾淨）"
        return {"code": "retail_out", "label": "🧹融資退場", "desc": desc, "short": "🧹融資退場", "tone": "neutral"}
    desc = "法人與散戶融資變動皆不大，籌碼維持中性觀望"
    return {"code": "neutral", "label": "中性觀望", "desc": desc, "short": "中性觀望", "tone": "neutral"}


def classify_volume(tech: Dict[str, Any], th: Dict[str, float]) -> Dict[str, Any]:
    ratio = tech.get("vol_ratio_5") if tech else None
    if not _valid(ratio) or ratio <= 0:
        return {"label": "—", "ratio_str": "—", "text": "—", "css_class": "", "tone": "neutral"}
    if tech.get("is_vol_surge"):
        label = "🔥出量攻擊"
        tone = "bull"
        css_class = "val-red"
    elif ratio >= 1.0:
        label = "溫和量增"
        tone = "neutral"
        css_class = ""
    else:
        label = "量縮整理"
        tone = "neutral"
        css_class = ""
    return {
        "label": label,
        "ratio_str": f"{ratio:.2f} 倍",
        "text": f"{ratio:.2f} 倍 ({label})",
        "css_class": css_class,
        "tone": tone,
    }


def classify_ma(tech: Dict[str, Any], ref_price: float) -> Dict[str, str]:
    if not tech or not _valid(tech.get("ma20")) or not tech.get("ma20"):
        return {"label": "技術面資料不足", "desc": "技術面均線資料不足", "css_class": "", "tone": "neutral"}
    ma5, ma20, ma60 = tech.get("ma5", 0), tech.get("ma20", 0), tech.get("ma60", 0)
    if tech.get("is_bullish_alignment"):
        return {"label": "👑 三線多頭排列", "desc": "👑 現價 > 5MA > 20MA > 60MA 呈三線多頭排列", "css_class": "val-red", "tone": "bull"}
    if tech.get("cross_20_60"):
        return {"label": "🌌 20MA 金叉 60MA", "desc": "🌌 20MA 向上黃金交叉 60MA，中長線趨勢翻多", "css_class": "val-red", "tone": "bull"}
    if tech.get("cross_5_60"):
        return {"label": "🧱 5MA 金叉 60MA", "desc": "🧱 5MA 向上黃金交叉 60MA 季線", "css_class": "val-red", "tone": "bull"}
    if tech.get("cross_5_20"):
        return {"label": "🚀 5MA 金叉 20MA", "desc": "🚀 5MA 帶量黃金交叉 20MA 月線", "css_class": "val-red", "tone": "bull"}
    if ma60 and ref_price < ma60:
        return {"label": "⚠️ 跌破季線偏弱", "desc": "⚠️ 現價位於 60MA 季線下方，中線架構偏弱整理", "css_class": "val-green", "tone": "bear"}
    if ma20 and ref_price < ma20:
        if ma5 and ma5 < ma20:
            return {"label": "📉 跌破月線整理", "desc": "📉 現價與 5MA 皆位於 20MA 月線下方，短線偏弱整理", "css_class": "val-green", "tone": "bear"}
        return {"label": "⚠️ 月線下方整理", "desc": "⚠️ 現價位於 20MA 月線下方進行修正整理", "css_class": "val-green", "tone": "bear"}
    return {"label": "均線區間整理", "desc": "現價守於月線與季線之上，均線於區間收斂整理", "css_class": "", "tone": "neutral"}


def price_zone(ref_price: float, tech: Dict[str, Any], profile: Dict[str, Any],
               vwap60: Optional[float], th: Dict[str, float]) -> Dict[str, Any]:
    """判定股價是否位於「高檔區」(供 🎯高檔了結 / 🎯波段賣頂 的位階驗證)"""
    out = {"is_high_zone": False, "high60": None, "pct_from_high": None, "bias60": None, "desc": "位階資料不足"}
    if not _valid(ref_price) or ref_price <= 0:
        return out
    kline = (profile or {}).get("kline_data") or {}
    candles = kline.get("candles") or []
    highs = [c[3] for c in candles[-60:] if len(c) >= 4 and _valid(c[3])]
    if highs:
        h60 = max(highs)
        out["high60"] = h60
        out["pct_from_high"] = round((h60 - ref_price) / h60 * 100, 2) if h60 > 0 else None
    if vwap60 and vwap60 > 0:
        out["bias60"] = round((ref_price - vwap60) / vwap60 * 100, 2)
    ma20 = (tech or {}).get("ma20")
    above_ma20 = _valid(ma20) and ma20 > 0 and ref_price >= ma20
    near_high = out["pct_from_high"] is not None and out["pct_from_high"] <= th["high_zone_from_high_pct"]
    rich_bias = out["bias60"] is not None and out["bias60"] >= th["high_zone_bias60_pct"]
    out["is_high_zone"] = bool(above_ma20 and (near_high or rich_bias))
    parts = []
    if out["pct_from_high"] is not None:
        parts.append(f"距60日高點 {out['pct_from_high']:.1f}%")
    if out["bias60"] is not None:
        parts.append(f"60日主力成本乖離 {out['bias60']:+.1f}%")
    parts.append("站上月線" if above_ma20 else "位於月線下")
    out["desc"] = ("高檔區" if out["is_high_zone"] else "非高檔區") + "（" + "、".join(parts) + "）"
    return out


def analyze_sbl_deal_forensics(
    sbl: Dict[str, Any],
    deals_payload: Optional[Dict[str, Any]],
    ref_price: float = 0.0,
    prev_borrow_diff: int = 0,
) -> Dict[str, Any]:
    """透視證交所 t13sa710 大筆借券成交明細（交易方式 × 費率 × 成本試算 × 擔保門檻 × 展期比對 × 借券賣出）。"""
    deals_on_date: List[Dict[str, Any]] = (deals_payload or {}).get("deals_on_date") or []
    if not deals_payload or not deals_on_date:
        reason = (deals_payload or {}).get("error") or (
            "證交所 t13sa710 查無當日大筆成交明細（可能為上櫃股、券商雙向借券內轉或連線受限）"
        )
        return {
            "available": False,
            "attempted": True,
            "reason": reason,
            "code": "unavailable",
            "label": "明細暫缺",
            "tone": "neutral",
        }

    ordered = sorted(deals_on_date, key=lambda d: int(d.get("lots") or 0), reverse=True)
    total_deal_lots = sum(int(d.get("lots") or 0) for d in ordered)
    if total_deal_lots <= 0:
        return {
            "available": False,
            "attempted": True,
            "reason": "t13sa710 回傳當日有效張數為 0",
            "code": "unavailable",
            "label": "明細暫缺",
            "tone": "neutral",
        }

    dominant = ordered[0]
    dominant_lots = int(dominant.get("lots") or 0)
    deal_type = str(dominant.get("deal_type") or "").strip() or "未知"
    weighted_fee_pct = round(
        sum(int(d.get("lots") or 0) * float(d.get("fee_rate_pct") or 0.0) for d in ordered) / total_deal_lots,
        2,
    )
    dom_price = float(dominant.get("close_price") or 0.0)
    price = dom_price if dom_price > 0 else float(ref_price or 0.0)
    total_notional_ntd = total_deal_lots * 1000 * price
    total_notional_yi = round(total_notional_ntd / 1e8, 2)
    dom_notional_ntd = dominant_lots * 1000 * price
    dom_notional_yi = round(dom_notional_ntd / 1e8, 2)
    use_total = len(ordered) > 1 and total_deal_lots > dominant_lots
    displayed_lots = total_deal_lots if use_total else dominant_lots
    notional_ntd = total_notional_ntd if use_total else dom_notional_ntd
    notional_yi = total_notional_yi if use_total else dom_notional_yi
    daily_fee_ntd = int(round(notional_ntd * (weighted_fee_pct / 100.0) / 365.0))
    term_days = int(dominant.get("term_days") or 182)
    term_fee_wan = round(notional_ntd * (weighted_fee_pct / 100.0) * (term_days / 365.0) / 10000.0, 2)
    collateral_140_yi = round(notional_yi * 1.4, 2)
    lots_phrase = (
        f"合計 {total_deal_lots:,} 張（最大單筆 {dominant_lots:,} 張）"
        if use_total
        else f"{dominant_lots:,} 張"
    )
    lots_short = f"合計{total_deal_lots:,}張" if use_total else f"{dominant_lots:,}張"

    if deal_type == "議借":
        collateral_note = (
            f"議借不受證交所 140% 強制擔保限制（可由海外/保管行約定擔保；公開市場需押約 {collateral_140_yi:.2f} 億）"
        )
    else:
        collateral_note = f"須繳交 140% 原始擔保品（現金約 {collateral_140_yi:.2f} 億或上市股 7 折抵繳）"

    recent_rates = [
        float(d.get("fee_rate_pct") or 0.0)
        for d in ((deals_payload or {}).get("recent_deals") or [])
        if int(d.get("lots") or 0) >= 100
    ]
    recent_median_fee_pct = round(float(statistics.median(recent_rates)), 2) if recent_rates else None

    sbl_sell_today = int((sbl or {}).get("sbl_sell_today") or 0)
    sbl_sell_diff = int((sbl or {}).get("sbl_sell_diff") or 0)
    sbl_borrow_diff = int((sbl or {}).get("sbl_borrow_diff") or 0)
    prev_b_diff = int(prev_borrow_diff or 0)
    is_rollover_pair = (
        prev_b_diff <= -max(300, int(total_deal_lots * 0.4))
        and total_deal_lots >= max(300, int(abs(prev_b_diff) * 0.25))
    )
    net_b_sfx = f"｜總餘{sbl_borrow_diff:+,}" if abs(sbl_borrow_diff) >= 500 else ""

    rate_cmp_note = (
        f"（近14日大單中位費率 {recent_median_fee_pct:.2f}%）"
        if recent_median_fee_pct is not None
        else ""
    )

    if (
        deal_type == "議借"
        and weighted_fee_pct <= 0.10
        and sbl_sell_today <= max(50, int(total_deal_lots * 0.05))
        and sbl_sell_diff <= 100
    ):
        code = "internal_rollover"
        label = "🔄外資低息調帳／展期"
        tone = "neutral"
        actor = "大型外資保管銀行／跨國投行 PB（自家或關係帳戶調度／到期展期）"
        pair_txt = f"，且前交易日才剛還券 {abs(prev_b_diff):,} 張" if is_rollover_pair else ""
        interpretation = (
            f"議借 {lots_phrase}（市值約 {notional_yi:.2f} 億）成交年息僅 {weighted_fee_pct:.2f}%{rate_cmp_note}，"
            f"日息約 {daily_fee_ntd:,} 元（{term_days}天約 {term_fee_wan:.2f} 萬），當日借券賣出僅 {sbl_sell_today:,} 張{pair_txt}；"
            "高度疑似換約展期或券池調度，非高價搶券放空。"
        )
        action_advice = (
            "勿被借券餘額暴增嚇到恐慌殺低；真正警戒改盯未來 2~3 日「單日借券賣出」是否放大突破 500~1,000 張。"
        )
        line_compact_text = (
            f"🔄大筆借券透視：議借{lots_short}@{weighted_fee_pct:.2f}%(日息{daily_fee_ntd:,}元)"
            f"賣{sbl_sell_today:,}張{net_b_sfx}→外資調帳非放空"
        )
    elif (
        (sbl_sell_diff >= max(200, int(total_deal_lots * 0.25)) or (sbl_sell_today >= 300 and sbl_sell_diff > 0))
        and (weighted_fee_pct >= 0.50 or deal_type in ("競價", "定價"))
    ):
        code = "active_short_raid"
        label = "🚨高息搶券＋實質空襲"
        tone = "bear"
        actor = "外資對沖基金／空方法人（付高息搶券並立即進場砸盤放空）"
        interpretation = (
            f"{deal_type} {lots_phrase}（市值約 {notional_yi:.2f} 億）成交年息 {weighted_fee_pct:.2f}%{rate_cmp_note}，"
            f"日息約 {daily_fee_ntd:,} 元（{term_days}天約 {term_fee_wan:.2f} 萬），"
            f"且當日借券賣出 {sbl_sell_today:,} 張（淨增 {sbl_sell_diff:+,} 張），屬實質付費搶券放空。"
        )
        action_advice = "真金白銀空方壓盤，嚴禁逢低攤平或急接刀；待單日借券賣出顯著降溫且站穩 5MA/月線再評估。"
        line_compact_text = (
            f"🚨高息借券空襲：{deal_type}{lots_short}@{weighted_fee_pct:.2f}%(日息{daily_fee_ntd:,}元)"
            f"+賣出{sbl_sell_today:,}張{net_b_sfx}→勿急接刀"
        )
    elif weighted_fee_pct >= 0.50 or deal_type in ("競價", "定價"):
        code = "high_cost_prep"
        label = "💣高息搶券備戰"
        tone = "warn"
        actor = "外資對沖基金／機構法人（付費搶券入池待命，或準備套利／避險）"
        interpretation = (
            f"{deal_type} {lots_phrase}（市值約 {notional_yi:.2f} 億）成交年息 {weighted_fee_pct:.2f}%{rate_cmp_note}，"
            f"日息約 {daily_fee_ntd:,} 元（{term_days}天約 {term_fee_wan:.2f} 萬），"
            f"當日借券賣出 {sbl_sell_today:,} 張（尚未大舉倒貨，但已負擔顯著券息成本）。"
        )
        action_advice = "具實質借券利息成本，切忌追高；密切追蹤隔日起借券賣出是否出籠（單日破 300~500 張宜減碼控風險）。"
        line_compact_text = (
            f"💣高息借券備戰：{deal_type}{lots_short}@{weighted_fee_pct:.2f}%(日息{daily_fee_ntd:,}元){net_b_sfx}→勿追高盯賣出"
        )
    else:
        code = "normal_institutional_sbl"
        label = "🏦法人常態議借／避險"
        tone = "neutral"
        actor = "外資投行 PB／機構法人常態避險、衍生品對沖或券池補庫"
        interpretation = (
            f"{deal_type} {lots_phrase}（市值約 {notional_yi:.2f} 億）成交年息 {weighted_fee_pct:.2f}%{rate_cmp_note}，"
            f"日息約 {daily_fee_ntd:,} 元（{term_days}天約 {term_fee_wan:.2f} 萬），當日借券賣出 {sbl_sell_today:,} 張。"
        )
        action_advice = "中性看待，搭配外資現貨買賣超與後續單日借券賣出變化判讀；若未出現連續借券賣出無須過度反應。"
        line_compact_text = (
            f"🏦借券明細：{deal_type}{lots_short}@{weighted_fee_pct:.2f}%(日息{daily_fee_ntd:,}元)｜賣{sbl_sell_today:,}張{net_b_sfx}"
        )

    prompt_summary = (
        f"[{label}] {deal_type}{lots_phrase}(市值{notional_yi:.2f}億) "
        f"@加權年息{weighted_fee_pct:.2f}% (日息約{daily_fee_ntd:,}元/{term_days}天約{term_fee_wan:.2f}萬), "
        f"當日賣出{sbl_sell_today:,}張(淨{sbl_sell_diff:+,})"
        + (f", 前日借券異動{prev_b_diff:+,}張(展期配對)" if is_rollover_pair else "")
        + f" -> {actor}；建議：{action_advice}"
    )

    return {
        "available": True,
        "attempted": True,
        "code": code,
        "label": label,
        "tone": tone,
        "deal_type": deal_type,
        "deal_count": len(ordered),
        "dominant_lots": dominant_lots,
        "total_deal_lots": total_deal_lots,
        "displayed_lots": displayed_lots,
        "weighted_fee_pct": weighted_fee_pct,
        "recent_median_fee_pct": recent_median_fee_pct,
        "close_price": round(price, 2),
        "notional_yi": notional_yi,
        "dominant_notional_yi": dom_notional_yi,
        "total_notional_yi": total_notional_yi,
        "daily_fee_ntd": daily_fee_ntd,
        "term_days": term_days,
        "term_fee_wan": term_fee_wan,
        "due_date_roc": str(dominant.get("due_date_roc") or ""),
        "collateral_140_yi": collateral_140_yi,
        "collateral_note": collateral_note,
        "sbl_sell_today": sbl_sell_today,
        "sbl_sell_diff": sbl_sell_diff,
        "prev_borrow_diff": prev_b_diff,
        "is_rollover_pair": is_rollover_pair,
        "actor": actor,
        "interpretation": interpretation,
        "action_advice": action_advice,
        "line_compact_text": line_compact_text,
        "prompt_summary": prompt_summary,
    }


def classify_sbl(sbl: Dict[str, Any], inst_net: float, vol_lots: float, th: Dict[str, float],
                 has_inst: bool = True) -> Dict[str, str]:
    """借券與借券賣出 ✕ 法人現貨 綜合意象判讀"""
    if not sbl:
        return {"code": "na", "label": "資料缺漏", "desc": "借券資料缺漏", "short": "資料缺漏", "tone": "neutral"}

    b_diff = sbl.get("sbl_borrow_diff", 0)
    s_diff = sbl.get("sbl_sell_diff", 0)
    s_bal = sbl.get("sbl_sell_balance", 0)
    b_bal = sbl.get("sbl_borrow_balance", 0)
    forensics = sbl.get("deal_forensics") or {}
    has_forensics = bool(forensics.get("available"))
    f_sfx = ""
    f_lots = int(forensics.get("displayed_lots") or forensics.get("dominant_lots") or 0)
    if has_forensics and forensics.get("code") == "active_short_raid":
        f_sfx = (
            f"（實測{forensics.get('deal_type', '')} {f_lots:,}張 "
            f"@ 年息{float(forensics.get('weighted_fee_pct', 0.0)):.2f}%，日息約{int(forensics.get('daily_fee_ntd', 0)):,}元）"
        )

    inst_big = has_inst and _big(inst_net, vol_lots, th["inst_min_lots"], th["inst_vol_pct"])
    b_big = _big(b_diff, vol_lots, th["sbl_min_lots"], th["sbl_vol_pct"])
    s_big = _big(s_diff, vol_lots, th["sbl_min_lots"], th["sbl_vol_pct"])

    # 1. 借券賣出大幅增加 (真金白銀壓盤/避險)
    if s_big and s_diff > 0:
        if inst_big and inst_net > 0:
            desc = f"現貨法人買超({inst_net:+,}張)但借券賣出同步大增({s_diff:+,}張)，疑為外資避險或套利鎖單{f_sfx}"
            return {"code": "hedge", "label": "⚠️現貨買✕借券賣", "desc": desc, "short": "⚠️避險鎖單", "tone": "neutral"}
        if inst_big and inst_net < 0:
            desc = f"法人現貨賣超({inst_net:+,}張)＋借券賣出大增({s_diff:+,}張)，空方雙重壓盤（總餘額{s_bal:,}張）{f_sfx}"
            return {"code": "double_short", "label": "🚨雙重空襲", "desc": desc, "short": "🚨雙重空襲", "tone": "bear"}
        desc = f"借券賣出淨增 {s_diff:+,} 張（餘額 {s_bal:,} 張），大戶空方實質壓盤{f_sfx}"
        return {"code": "sbl_sell", "label": "🔻借券賣出壓盤", "desc": desc, "short": "🔻借券壓盤", "tone": "bear"}

    # 2. 借券賣出大幅還券 (空單回補)
    if s_big and s_diff < 0:
        desc = f"借券賣出還券回補 {abs(s_diff):,} 張（剩餘賣出餘額 {s_bal:,} 張），空方力道減弱或止跌訊號"
        return {"code": "sbl_cover", "label": "🔄空單還券回補", "desc": desc, "short": "🔄空單回補", "tone": "bull"}

    # 3. 借券餘額大增但借券賣出未動 (依 t13sa710 費率透視區分調帳/備戰/補庫)
    if b_big and b_diff > 0 and s_diff <= 0:
        if has_forensics:
            f_code = forensics.get("code")
            if f_code == "internal_rollover":
                desc = (
                    f"借券總餘額增 {b_diff:+,} 張（達 {b_bal:,} 張），惟證交所明細為低息議借 "
                    f"{f_lots:,} 張 @ 年息{float(forensics.get('weighted_fee_pct', 0.0)):.2f}%"
                    f"（日息約{int(forensics.get('daily_fee_ntd', 0)):,}元）且借券賣出僅 {int(forensics.get('sbl_sell_today', 0)):,} 張，"
                    "高度疑似外資內部調帳或到期展期，非搶券放空"
                )
                return {"code": "sbl_rollover", "label": "🔄低息議借調帳", "desc": desc, "short": "🔄低息調帳", "tone": "neutral"}
            if f_code == "high_cost_prep":
                desc = (
                    f"借券總餘額大增 {b_diff:+,} 張（達 {b_bal:,} 張），實測{forensics.get('deal_type', '')} "
                    f"{f_lots:,} 張 @ 年息{float(forensics.get('weighted_fee_pct', 0.0)):.2f}%"
                    f"（日息約{int(forensics.get('daily_fee_ntd', 0)):,}元），空方法人付費搶券入池待命，須緊盯次日借券賣出"
                )
                return {"code": "sbl_prep", "label": "💣借券備戰", "desc": desc, "short": "💣借券備戰", "tone": "neutral"}
            if f_code == "normal_institutional_sbl":
                desc = (
                    f"借券總餘額增 {b_diff:+,} 張（達 {b_bal:,} 張），實測{forensics.get('deal_type', '')} "
                    f"{f_lots:,} 張 @ 年息{float(forensics.get('weighted_fee_pct', 0.0)):.2f}%"
                    f"（日息約{int(forensics.get('daily_fee_ntd', 0)):,}元），借券賣出未明顯放大，暫屬常態補庫或避險"
                )
                return {"code": "sbl_restock", "label": "🏦常態議借補庫", "desc": desc, "short": "🏦常態補庫", "tone": "neutral"}
        desc = f"借券總餘額大增 {b_diff:+,} 張（達 {b_bal:,} 張）但借券賣出未增，大戶備妥子彈待命"
        return {"code": "sbl_prep", "label": "💣借券備戰", "desc": desc, "short": "💣借券備戰", "tone": "neutral"}

    # 4. 借券大量還券 (潛在空方退潮)
    if b_big and b_diff < 0:
        desc = f"借券總餘額減少 {abs(b_diff):,} 張（餘 {b_bal:,} 張），整體借券部位收斂"
        return {"code": "sbl_shrink", "label": "🧹借券部位收斂", "desc": desc, "short": "🧹借券收斂", "tone": "bull"}

    desc = f"借券({b_diff:+,}張)與借券賣出({s_diff:+,}張)單日變動皆不大，整體中性"
    return {"code": "neutral", "label": "中性平穩", "desc": desc, "short": "中性平穩", "tone": "neutral"}


def classify_volume_ignition(metrics: Dict[str, Any], th: Dict[str, float]) -> Dict[str, Any]:
    """量比價先行（均量比放大＋價未噴遠）起漲／高檔爆量出貨／隔日沖風險偵測"""
    empty = {"code": "none", "label": "無異常放量", "desc": "", "tone": "neutral", "alert_text": ""}
    tech = metrics.get("technical_summary") or {}
    ratio = tech.get("vol_ratio_prev5")
    if not _valid(ratio) or ratio <= 0:
        ratio = tech.get("vol_ratio_5")
    if not _valid(ratio) or ratio <= 0:
        return empty

    consec = bool(tech.get("vol_consec_expand", False))
    if not (ratio >= 2.2 or (ratio >= 1.8 and consec)):
        return empty

    change_pct = tech.get("change_pct")
    prev_chg = tech.get("prev_change_pct")
    ref_price = metrics.get("reference_price") or tech.get("close") or 0.0
    ma5 = tech.get("ma5") or 0.0
    ma20 = tech.get("ma20") or 0.0
    is_red_k = tech.get("is_red_k")
    bias20 = (
        ((ref_price - ma20) / ma20 * 100.0)
        if (_valid(ma20) and ma20 > 0 and _valid(ref_price) and ref_price > 0)
        else 0.0
    )

    inst = metrics.get("institutional_summary") or {}
    inst_net = int(inst.get("institutional_total_net", 0) or 0)
    w1 = (metrics.get("windows_metrics") or {}).get(1, {})
    day_trader_ratio = sum(
        float(b.get("ratio", 0.0) or 0.0)
        for b in w1.get("top_buyers", [])
        if "隔日沖" in b.get("tags", [])
    )
    dt_ratio = (metrics.get("day_trade_summary") or {}).get("day_trade_ratio")
    zone = metrics.get("price_zone") or {}
    is_high = bool(zone.get("is_high_zone")) or (bias20 > 12.0)

    swing_masters = (metrics.get("smart_brokers") or {}).get("swing_masters", [])
    cert_selling = [
        s["broker_name"]
        for s in swing_masters
        if s.get("is_1y_certified")
        and (s.get("net_5d", 0) <= -15 or s.get("net_1d", 0) <= -10)
    ]

    # 1. 高檔爆量滯漲／出貨警訊
    if is_high and (
        is_red_k is False
        or (_valid(change_pct) and change_pct < 1.5)
        or inst_net < 0
        or bool(cert_selling)
    ):
        desc = (
            f"前5日均量比達 {ratio:.2f} 倍，惟位階偏高（月乖離 {bias20:+.1f}%）"
            f"且出現滯漲或籌碼逢高調節（法人 {inst_net:+,} 張），嚴防主力藉放量拉高出貨！"
        )
        return {
            "code": "high_vol_stall",
            "label": "⚠️高檔爆量滯漲",
            "desc": desc,
            "tone": "bear",
            "alert_text": f"⚠️ 【高檔爆量滯漲警訊】{desc}",
        }

    # 2. 低／中檔放量起漲窗口檢查（價未噴遠、前日未漲停、紅K站上5MA、無過高乖離）
    chg_ok = (_valid(change_pct) and 0.5 <= change_pct <= 5.5) or (change_pct is None and is_red_k is True)
    prev_ok = (not _valid(prev_chg)) or (prev_chg < 6.5)
    above_5ma = (not _valid(ma5)) or (ma5 <= 0) or (ref_price >= ma5)
    if chg_ok and prev_ok and above_5ma and (is_red_k is not False) and (bias20 <= 12.0):
        chg_str = f"{change_pct:+.2f}%" if _valid(change_pct) else "紅K收漲"
        real_vol_ratio_prev5 = (
            round(ratio * max(0.0, 1.0 - float(dt_ratio) / 100.0), 2)
            if dt_ratio is not None
            else None
        )
        is_dt_heavy = (
            day_trader_ratio >= th.get("ignition_day_trader_ratio", 15.0)
            or (dt_ratio is not None and float(dt_ratio) >= 50.0)
            or (real_vol_ratio_prev5 is not None and real_vol_ratio_prev5 < 1.3)
        )
        if is_dt_heavy:
            dt_str = f"{float(dt_ratio):.1f}%" if dt_ratio is not None else "N/A"
            real_str = (
                f"、扣當沖實量比 {real_vol_ratio_prev5:.2f} 倍"
                + ("未達 1.3 倍" if real_vol_ratio_prev5 < 1.3 else "")
                if real_vol_ratio_prev5 is not None
                else ""
            )
            desc = (
                f"前5日均量比放大至 {ratio:.2f} 倍且價位未噴遠（{chg_str}），"
                f"惟隔日沖佔比 {day_trader_ratio:.1f}%／當沖比 {dt_str}{real_str}，屬短線虛量或當沖過熱，嚴防早盤或尾盤倒貨！"
            )
            return {
                "code": "ignition_daytrader",
                "label": "⚠️放量起漲防當沖／隔日沖",
                "desc": desc,
                "tone": "warn",
                "alert_text": f"⚠️ 【放量起漲防當沖／隔日沖】{desc}",
            }

        if inst_net >= 0 and not cert_selling:
            consec_tag = "＋連兩日量增" if consec else ""
            real_note = (
                f"（當沖 {float(dt_ratio):.1f}%、扣當沖實量比 {real_vol_ratio_prev5:.2f} 倍）"
                if real_vol_ratio_prev5 is not None
                else ""
            )
            desc = (
                f"前5日均量比放大至 {ratio:.2f} 倍{consec_tag}{real_note}，漲幅 {chg_str} 站穩 5MA 且尚未遠離均線"
                f"（月乖離 {bias20:+.1f}%），法人買超 {inst_net:+,} 張護航，具標準『量比價先行』起漲發動特徵！"
            )
            return {
                "code": "ignition_bull",
                "label": "🚀量比價先行起漲",
                "desc": desc,
                "tone": "bull",
                "alert_text": f"🚀 【量比價先行・籌碼起漲點火】{desc}",
            }

    return empty


def derive_signals(metrics: Dict[str, Any], th: Dict[str, float]) -> Dict[str, Any]:
    tech = metrics.get("technical_summary") or {}
    inst = metrics.get("institutional_summary") or {}
    margin = metrics.get("margin_summary") or {}
    sbl = metrics.get("sbl_summary") or {}
    ref_price = metrics.get("reference_price") or 0.0
    vol_lots = tech.get("volume") or 0
    has_close = bool(metrics.get("close_price"))
    return {
        "price_str": fmt_price(ref_price),
        "price_label": "當日收盤價" if has_close else "參考價（分點均價，非收盤價）",
        "inst": classify_institutional(inst, vol_lots, th),
        "sediment": classify_sediment(inst.get("institutional_total_net", 0), margin.get("margin_diff", 0),
                                      vol_lots, th, has_inst=bool(inst), has_margin=bool(margin)),
        "sbl": classify_sbl(sbl, inst.get("institutional_total_net", 0), vol_lots, th, has_inst=bool(inst)),
        "volume": classify_volume(tech, th),
        "ma": classify_ma(tech, ref_price),
        "zone": metrics.get("price_zone") or {},
        "ignition": classify_volume_ignition(metrics, th),
    }
