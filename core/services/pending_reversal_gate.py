"""兩段式轉向平倉 → 等待確認 → 反向開倉（A 方案）核心閘門模組。

按 symbol 獨立維護記憶體狀態（服務重啟自動清空，避免殘留狀態誤觸發）。
所有進出場與順逆風權重規則多空 100% 鏡像對稱。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

# ── Feature Flag 與可調參數（關閉總開關即可 100% 退回既有舊邏輯）──
ENABLE_TWO_STAGE_REVERSAL_PLAN_A = True    # 總開關：啟用 A 方案兩段式轉向平倉與反向開倉閘門
ENABLE_PLAN_A_LONG_REVERSAL = True         # 多單方向獨立開關（空轉多）
ENABLE_PLAN_A_SHORT_REVERSAL = True        # 空單方向獨立開關（多轉空）
ENABLE_WATERFALL_PENDING_REVERSAL = True   # 急衝大瀑布反轉平倉後是否登記 PendingReversal（仍須過冷卻與乖離收斂）
PENDING_REV_3M_FAST_EMA_SPAN = 7           # 3M 快線週期（預設 7 即 3M EMA7，可切 3 比較 EMA3）
PENDING_REV_5M_MA_SPAN = 7                 # 5M 順逆風參考均線週期（預設 7 即 5M EMA7，對齊 ema7_5m）
PENDING_REV_MAX_WAIT_BARS = 4              # 最大等待已收盤 1M K 棒數（3~5 根可調），逾時自動作廢
PENDING_REV_COOLDOWN_BARS = 1              # 平倉後冷卻根數（至少間隔 1 根完整收線才評估反向開倉）
PENDING_REV_COUNTER_5M_SIZE_RATIO = 0.50   # 逆 5M 方向（含貼齊均線）進場時的保守倉位比例（順 5M 為 1.0）


@dataclass
class PendingReversal:
    symbol: str
    target_side: str  # "LONG" or "SHORT"
    trigger_bar_ts: int
    max_wait_bars: int = PENDING_REV_MAX_WAIT_BARS
    last_dist_atr: Optional[float] = None
    meta: Dict[str, Any] = field(default_factory=dict)


# 按交易對獨立維護（重啟不持久化，防止殘留狀態誤觸發）
_PENDING_REVERSALS: Dict[str, PendingReversal] = {}


def _norm_sym(symbol: str) -> str:
    return str(symbol or "").upper().strip()


def register_pending_reversal(
    symbol: str,
    target_side: str,
    trigger_bar_ts: int,
    *,
    max_wait_bars: int = PENDING_REV_MAX_WAIT_BARS,
    meta: Optional[Dict[str, Any]] = None,
) -> Optional[PendingReversal]:
    side_u = str(target_side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return None
    sym = _norm_sym(symbol)
    pr = PendingReversal(
        symbol=sym,
        target_side=side_u,
        trigger_bar_ts=int(trigger_bar_ts or 0),
        max_wait_bars=int(max_wait_bars),
        meta=dict(meta or {}),
    )
    _PENDING_REVERSALS[sym] = pr
    return pr


def get_pending_reversal(symbol: str) -> Optional[PendingReversal]:
    return _PENDING_REVERSALS.get(_norm_sym(symbol))


def clear_pending_reversal(symbol: str) -> None:
    _PENDING_REVERSALS.pop(_norm_sym(symbol), None)


def should_register_pending_reversal(exit_reason: str, closed_side: str) -> Optional[str]:
    """判斷該平倉原因是否應登記待觀察反向意圖（回傳目標方向 'LONG'/'SHORT' 或 None）。
    - 3M 快線穿中軌轉向平倉：一律登記反向。
    - 反向大瀑布急衝平倉：由 ENABLE_WATERFALL_PENDING_REVERSAL 控制是否登記。
    - 純鎖利、保本、硬止損：不登記，避免洗盤誤觸發。
    """
    if not ENABLE_TWO_STAGE_REVERSAL_PLAN_A:
        return None
    r = str(exit_reason or "").upper()
    s = str(closed_side or "").upper()
    if s not in {"LONG", "SHORT"}:
        if "LONG" in r:
            s = "LONG"
        elif "SHORT" in r:
            s = "SHORT"
        else:
            return None
    target = "SHORT" if s == "LONG" else "LONG"
    if (target == "LONG" and not ENABLE_PLAN_A_LONG_REVERSAL) or (
        target == "SHORT" and not ENABLE_PLAN_A_SHORT_REVERSAL
    ):
        return None
    if "EXIT_3M_EMA3_KC_MID_REVERSAL" in r:
        return target
    if ENABLE_WATERFALL_PENDING_REVERSAL and "EXIT_INTRABAR_WATERFALL" in r:
        return target
    return None


def clear_all_pending_reversals() -> None:
    _PENDING_REVERSALS.clear()


def detect_3m_ema3_kc_mid_cross(
    closed_3m: Any,
    *,
    fast_span: int = PENDING_REV_3M_FAST_EMA_SPAN,
) -> Optional[str]:
    """判定已收盤 3M 快線（預設 3M EMA7，可切 EMA3）是否上穿或下穿黑色 3M KC 中軌。
    回傳 "LONG"（上穿）、"SHORT"（下穿）或 None（未穿越）。
    """
    if closed_3m is None or len(closed_3m) < 2 or "kc_middle" not in closed_3m.columns:
        return None
    try:
        mid_c = float(closed_3m["kc_middle"].iloc[-1])
        mid_p = float(closed_3m["kc_middle"].iloc[-2])
        col_fast = f"ema{int(fast_span)}"
        e_s = (
            closed_3m[col_fast].astype(float)
            if col_fast in closed_3m.columns
            else closed_3m["close"].astype(float).ewm(span=int(fast_span), adjust=False).mean()
        )
        e_c, e_p = float(e_s.iloc[-1]), float(e_s.iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in (mid_c, mid_p, e_c, e_p)):
        return None
    if e_p <= mid_p and e_c > mid_c:
        return "LONG"
    if e_p >= mid_p and e_c < mid_c:
        return "SHORT"
    return None


detect_3m_fast_ema_kc_mid_cross = detect_3m_ema3_kc_mid_cross


def evaluate_pending_reversal_entry(
    symbol: str,
    closed_1m: Any,
    closed_3m: Any,
    closed_5m: Any,
    quote_val: float,
    *,
    has_position: bool = False,
    exit_in_flight: bool = False,
    cooldown_bars: int = PENDING_REV_COOLDOWN_BARS,
    fast_span_3m: int = PENDING_REV_3M_FAST_EMA_SPAN,
    ma_span_5m: int = PENDING_REV_5M_MA_SPAN,
    counter_5m_size_ratio: float = PENDING_REV_COUNTER_5M_SIZE_RATIO,
) -> Tuple[bool, str, float, Dict[str, Any]]:
    """第二階段反向開倉閘門（等待確認後再放行）。
    回傳: (allowed, reason_code, size_ratio, meta)
    """
    sym = _norm_sym(symbol)
    pr = _PENDING_REVERSALS.get(sym)
    if pr is None:
        return False, "NO_PENDING_REVERSAL", 0.0, {}

    if exit_in_flight:
        return False, "PENDING_REV_WAIT_CLOSE_COMPLETE", 0.0, {"target_side": pr.target_side}

    if has_position:
        clear_pending_reversal(sym)
        return False, "PENDING_REV_CLEARED_HAS_POSITION", 0.0, {}

    if (pr.target_side == "LONG" and not ENABLE_PLAN_A_LONG_REVERSAL) or (
        pr.target_side == "SHORT" and not ENABLE_PLAN_A_SHORT_REVERSAL
    ):
        clear_pending_reversal(sym)
        return False, "PENDING_REV_SIDE_DISABLED", 0.0, {"target_side": pr.target_side}

    if closed_1m is None or len(closed_1m) < 2 or not (math.isfinite(quote_val) and quote_val > 0):
        return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {"target_side": pr.target_side}

    # 計算已過 1M K 棒數（以時間戳 60_000ms 為基準對齊）
    try:
        ts_raw = float(closed_1m["timestamp"].iloc[-1]) if "timestamp" in closed_1m.columns else 0.0
        curr_ts_ms = int(ts_raw * 1000.0) if (0 < ts_raw < 1e11) else int(ts_raw)
    except (KeyError, TypeError, ValueError, IndexError):
        curr_ts_ms = 0

    if pr.trigger_bar_ts > 0 and curr_ts_ms > 0:
        bars_elapsed = max(0, (curr_ts_ms - pr.trigger_bar_ts) // 60_000)
    else:
        bars_elapsed = 1

    # 1. 逾時作廢（Invalidation: Expired）
    if bars_elapsed > pr.max_wait_bars:
        clear_pending_reversal(sym)
        return False, "PENDING_REV_EXPIRED", 0.0, {
            "target_side": pr.target_side, "bars_elapsed": bars_elapsed, "max_wait_bars": pr.max_wait_bars,
        }

    # 2. 冷卻防重入（至少間隔 cooldown_bars 根完整收線）
    if bars_elapsed < int(cooldown_bars):
        return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {
            "target_side": pr.target_side, "bars_elapsed": bars_elapsed, "cooldown_bars": int(cooldown_bars),
        }

    # 3. 結構失效作廢（3M 快線重新穿回原本方向）
    if closed_3m is not None and len(closed_3m) >= 1 and "kc_middle" in closed_3m.columns:
        try:
            mid3_c = float(closed_3m["kc_middle"].iloc[-1])
            col_fast = f"ema{int(fast_span_3m)}"
            e3_s = (
                closed_3m[col_fast].astype(float)
                if col_fast in closed_3m.columns
                else closed_3m["close"].astype(float).ewm(span=int(fast_span_3m), adjust=False).mean()
            )
            e3_c = float(e3_s.iloc[-1])
            if math.isfinite(mid3_c) and math.isfinite(e3_c):
                invalidated = (pr.target_side == "LONG" and e3_c <= mid3_c) or (
                    pr.target_side == "SHORT" and e3_c >= mid3_c
                )
                if invalidated:
                    clear_pending_reversal(sym)
                    return False, "PENDING_REV_STRUCTURE_INVALIDATED", 0.0, {
                        "target_side": pr.target_side, "ema3_3m": round(e3_c, 8), "kc_mid_3m": round(mid3_c, 8),
                    }
        except (KeyError, TypeError, ValueError, IndexError):
            pass

    # 4. 乖離過濾（沿用既有 1M 中軌乖離計算邏輯；乖離過大或仍在惡化擴張則暫緩等待收斂）
    try:
        mid_1m = float(closed_1m["kc_middle"].iloc[-1]) if "kc_middle" in closed_1m.columns else 0.0
        atr_1m = float(closed_1m["atr"].iloc[-1]) if "atr" in closed_1m.columns else 0.0
    except (KeyError, TypeError, ValueError, IndexError):
        mid_1m, atr_1m = 0.0, 0.0

    from core.services.entry_firewall import check_overextended_from_mid

    oe_ok, _, _, oe_meta = check_overextended_from_mid(pr.target_side, quote_val, mid_1m, atr_1m)
    curr_dist_atr = (abs(quote_val - mid_1m) / atr_1m) if (mid_1m > 0 and atr_1m > 0) else 0.0
    worsening = (pr.last_dist_atr is not None) and (curr_dist_atr > pr.last_dist_atr + 0.05) and (curr_dist_atr > 1.5)
    pr.last_dist_atr = curr_dist_atr
    if (not oe_ok) or worsening:
        return False, "PENDING_REV_WAIT_DEVIATION_CONVERGE", 0.0, {
            "target_side": pr.target_side, "dist_atr": round(curr_dist_atr, 3), "oe_meta": oe_meta,
        }

    # 5. 5M 均線順逆風權重（順 5M 給標準倉 1.0；逆 5M 給減碼倉 counter_5m_size_ratio）
    with_5m = True
    ema_5m_val = 0.0
    if closed_5m is not None and len(closed_5m) >= 1:
        try:
            col_name = f"ema{int(ma_span_5m)}"
            e5_s = (
                closed_5m[col_name].astype(float)
                if col_name in closed_5m.columns
                else closed_5m["close"].astype(float).ewm(span=int(ma_span_5m), adjust=False).mean()
            )
            ema_5m_val = float(e5_s.iloc[-1])
            if math.isfinite(ema_5m_val) and ema_5m_val > 0:
                with_5m = (quote_val > ema_5m_val) if pr.target_side == "LONG" else (quote_val < ema_5m_val)
        except (KeyError, TypeError, ValueError, IndexError):
            with_5m = True

    size_ratio = 1.0 if with_5m else float(counter_5m_size_ratio)
    reason_code = "PENDING_REV_PASS_WITH_5M" if with_5m else "PENDING_REV_PASS_COUNTER_5M_REDUCED"
    meta = {
        "target_side": pr.target_side,
        "bars_elapsed": bars_elapsed,
        "size_ratio": size_ratio,
        "ema_5m": round(ema_5m_val, 8),
        "dist_atr": round(curr_dist_atr, 3),
    }
    # 放行送單前由呼叫端或此處立即清除 PendingReversal，防止重複觸發
    clear_pending_reversal(sym)
    return True, reason_code, size_ratio, meta
