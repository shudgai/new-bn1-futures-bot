"""兩段式轉向平倉 → 等待確認 → 反向開倉（A 方案）核心閘門模組。

按 symbol 獨立維護記憶體狀態（服務重啟自動清空，避免殘留狀態誤觸發）。
所有進出場與順逆風權重規則多空 100% 鏡像對稱。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

# ── 集中式 Config 參數結構（支援一鍵啟停、多空開關與 5M/3M 量化門檻）──
PLAN_A_CONFIG: Dict[str, Any] = {
    "enable_plan_a_two_stage_reversal": True,   # 總開關（False = 100% 退回舊邏輯）
    "enable_long_reversal": True,               # 多單方向獨立開關
    "enable_short_reversal": True,              # 空單方向獨立開關
    "fast_ema_3m_span": 7,                      # 3M 快線週期（預設 7，可一鍵切 3 比較 EMA3）
    "ema_5m_fast_span": 7,                      # 5M 快線（5M EMA7）
    "ema_5m_slow_span": 10,                     # 5M 慢線（5M EMA10）
    "ema_5m_min_spread_pct": 0.0005,            # 雙線貼近度門檻（0.05%，低於此視為震盪鈍化）
    "ema_5m_min_slope_pct": 0.0002,             # 5M 均線斜率走平門檻（0.02%）
    "counter_5m_mode": "REDUCE",                # 逆 5M／鈍化模式："REDUCE"（減碼放行）或 "BLOCK"（嚴格禁開）
    "counter_5m_size_ratio": 0.40,              # REDUCE 模式保守倉位比例（0.3x ~ 0.5x 可調）
    "cooldown_1m_bars": 1,                      # 平倉歸零後冷卻 1M 收線根數
    "expire_3m_bars": 5,                        # PendingReversal 最大等待 3M K 棒數（4~6 根可調）
    "profit_lock_watch_3m_bars": 3,             # 鎖利／移動停利平倉後 3M 交叉觀察最大視窗（3 根 3M K 棒）
}

# 4 態狀態機常數（按每個 Symbol 獨立維護）
STATE_FLAT = "FLAT"
STATE_IN_POSITION = "IN_POSITION"
STATE_CLOSING = "CLOSING"
STATE_PENDING_REVERSAL = "PENDING_REVERSAL"

_SYMBOL_STATES: Dict[str, str] = {}
_PROFIT_LOCK_WATCH: Dict[str, Dict[str, Any]] = {}  # {sym: {"closed_side": ..., "trigger_ts": ...}}

# 向下相容舊常數別名
ENABLE_TWO_STAGE_REVERSAL_PLAN_A = True    # 總開關：啟用 A 方案兩段式轉向平倉與反向開倉閘門
ENABLE_PLAN_A_LONG_REVERSAL = True         # 多單方向獨立開關（空轉多）
ENABLE_PLAN_A_SHORT_REVERSAL = True        # 空單方向獨立開關（多轉空）
ENABLE_WATERFALL_PENDING_REVERSAL = True   # 急衝大瀑布反轉平倉後是否登記 PendingReversal（仍須過冷卻與乖離收斂）
ENABLE_TRUE_PIVOT_PENDING_REVERSAL = True  # 真峰谷(EXIT_TRUE_PEAK/VALLEY_PIVOT)平倉後自動登記反手試單（不破底/頂即放行）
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
    if ENABLE_TRUE_PIVOT_PENDING_REVERSAL and ("EXIT_TRUE_PEAK_PIVOT" in r or "EXIT_TRUE_VALLEY_PIVOT" in r):
        return target
    if ENABLE_WATERFALL_PENDING_REVERSAL and "EXIT_INTRABAR_WATERFALL" in r:
        return target
    return None


def evaluate_true_pivot_reversal_confirm(
    symbol: str,
    closed_1m: Any,
    closed_5m: Any,
    quote_val: float,
    *,
    pivot_extreme_price: float = 0.0,
    has_position: bool = False,
) -> Tuple[bool, str, float, Dict[str, Any]]:
    """真峰谷平倉後反手試單確認（多空 100% 對稱）：
    下一根 1M 收盤確認不破谷底新低（做多）／不破峰頂新高（做空）即放行（順 5M 1.0x、逆 5M 0.5x）。
    """
    sym = _norm_sym(symbol)
    pr = _PENDING_REVERSALS.get(sym)
    if pr is None:
        return False, "NO_PENDING_REVERSAL", 0.0, {}
    if has_position:
        clear_pending_reversal(sym)
        return False, "PENDING_REV_CLEARED_HAS_POSITION", 0.0, {}
    if closed_1m is None or len(closed_1m) < 1:
        return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {}

    try:
        o0 = float(closed_1m["open"].iloc[-1])
        h0 = float(closed_1m["high"].iloc[-1])
        l0 = float(closed_1m["low"].iloc[-1])
        c0 = float(closed_1m["close"].iloc[-1])
        ts_raw = float(closed_1m["timestamp"].iloc[-1]) if "timestamp" in closed_1m.columns else 0.0
        curr_ts_ms = int(ts_raw * 1000.0) if (0 < ts_raw < 1e11) else int(ts_raw)
    except (KeyError, TypeError, ValueError, IndexError):
        return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {}

    bars_elapsed = max(0, (curr_ts_ms - pr.trigger_bar_ts) // 60_000) if (pr.trigger_bar_ts > 0 and curr_ts_ms > 0) else 1
    if bars_elapsed < 1:
        return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {"target_side": pr.target_side}
    if bars_elapsed > pr.max_wait_bars:
        clear_pending_reversal(sym)
        return False, "PENDING_REV_EXPIRED", 0.0, {"target_side": pr.target_side}

    # 破底（多）或破頂（空）立即作廢
    if pr.target_side == "LONG":
        if pivot_extreme_price > 0 and l0 < pivot_extreme_price:
            clear_pending_reversal(sym)
            return False, "PENDING_REV_STRUCTURE_INVALIDATED", 0.0, {"target_side": "LONG"}
        if c0 < o0:
            return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {"target_side": "LONG"}
    else:
        if pivot_extreme_price > 0 and h0 > pivot_extreme_price:
            clear_pending_reversal(sym)
            return False, "PENDING_REV_STRUCTURE_INVALIDATED", 0.0, {"target_side": "SHORT"}
        if c0 > o0:
            return False, "PENDING_REV_WAIT_COOLDOWN", 0.0, {"target_side": "SHORT"}

    with_5m = True
    if closed_5m is not None and len(closed_5m) >= 1:
        try:
            e5_s = closed_5m["ema7"].astype(float) if "ema7" in closed_5m.columns else closed_5m["close"].astype(float).ewm(span=7, adjust=False).mean()
            e5_v = float(e5_s.iloc[-1])
            if math.isfinite(e5_v) and e5_v > 0:
                with_5m = (quote_val > e5_v) if pr.target_side == "LONG" else (quote_val < e5_v)
        except (KeyError, TypeError, ValueError, IndexError):
            with_5m = True

    size_ratio = 1.0 if with_5m else float(PENDING_REV_COUNTER_5M_SIZE_RATIO)
    code = "PENDING_REV_PASS_WITH_5M" if with_5m else "PENDING_REV_PASS_COUNTER_5M_REDUCED"
    clear_pending_reversal(sym)
    return True, code, size_ratio, {"target_side": pr.target_side, "size_ratio": size_ratio}


def clear_all_pending_reversals() -> None:
    _PENDING_REVERSALS.clear()
    _SYMBOL_STATES.clear()
    _PROFIT_LOCK_WATCH.clear()


def get_symbol_state(symbol: str) -> str:
    return _SYMBOL_STATES.get(_norm_sym(symbol), STATE_FLAT)


def sync_symbol_state_on_startup(symbol: str, position_amt: float) -> str:
    """服務重啟狀態同步：清空記憶體 PendingReversal，依交易所真實持倉設定 IN_POSITION 或 FLAT。"""
    sym = _norm_sym(symbol)
    _PENDING_REVERSALS.pop(sym, None)
    _PROFIT_LOCK_WATCH.pop(sym, None)
    state = STATE_IN_POSITION if abs(float(position_amt or 0.0)) > 0.0 else STATE_FLAT
    _SYMBOL_STATES[sym] = state
    return state


def mark_symbol_closing(symbol: str) -> str:
    sym = _norm_sym(symbol)
    _SYMBOL_STATES[sym] = STATE_CLOSING
    return STATE_CLOSING


def record_profit_lock_watch(symbol: str, closed_side: str, trigger_bar_ts: int) -> None:
    """鎖利／移動停利／1M中軌平倉後回到 FLAT，並登記短期 3M 交叉觀察視窗（預設 3 根 3M K 棒）。"""
    sym = _norm_sym(symbol)
    _SYMBOL_STATES[sym] = STATE_FLAT
    _PROFIT_LOCK_WATCH[sym] = {
        "closed_side": str(closed_side or "").upper(),
        "trigger_bar_ts": int(trigger_bar_ts or 0),
    }


def check_profit_lock_watch_upgrade(
    symbol: str,
    closed_3m: Any,
    curr_ts_ms: int,
    *,
    config: Optional[Dict[str, Any]] = None,
) -> Optional[PendingReversal]:
    """在鎖利平倉後的 3 根 3M K 棒視窗內，若 3M 快線確實穿越 3M KC 中軌，自動升級為 PENDING_REVERSAL；逾時清除回 FLAT。"""
    cfg = config or PLAN_A_CONFIG
    sym = _norm_sym(symbol)
    watch = _PROFIT_LOCK_WATCH.get(sym)
    if not watch:
        return None
    max_watch_3m = int(cfg.get("profit_lock_watch_3m_bars", 3))
    elapsed_3m = max(0, (int(curr_ts_ms) - int(watch["trigger_bar_ts"])) // 180_000)
    if elapsed_3m > max_watch_3m:
        _PROFIT_LOCK_WATCH.pop(sym, None)
        return None
    cross = detect_3m_ema3_kc_mid_cross(closed_3m, fast_span=int(cfg.get("fast_ema_3m_span", 7)))
    expected_target = "SHORT" if watch["closed_side"] == "LONG" else "LONG"
    if cross == expected_target:
        _PROFIT_LOCK_WATCH.pop(sym, None)
        _SYMBOL_STATES[sym] = STATE_PENDING_REVERSAL
        return register_pending_reversal(
            sym, expected_target, trigger_bar_ts=int(curr_ts_ms),
            max_wait_bars=int(cfg.get("expire_3m_bars", 5)) * 3,
        )
    return None


def evaluate_5m_ema7_ema10_regime(
    closed_5m: Any,
    target_side: str,
    *,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, float, Dict[str, Any]]:
    """5M EMA7 / EMA10 方向濾網與順逆風權重判定（含量化 Spread 與 Slope 門檻）。
    回傳: (allowed, reason_code, size_ratio, meta)
    """
    cfg = config or PLAN_A_CONFIG
    side_u = str(target_side or "").upper()
    if closed_5m is None or len(closed_5m) < 2 or side_u not in {"LONG", "SHORT"}:
        return True, "PASS_5M_ALIGNED", 1.0, {}

    f_span = int(cfg.get("ema_5m_fast_span", 7))
    s_span = int(cfg.get("ema_5m_slow_span", 10))
    min_spread = float(cfg.get("ema_5m_min_spread_pct", 0.0005))
    min_slope = float(cfg.get("ema_5m_min_slope_pct", 0.0002))
    mode = str(cfg.get("counter_5m_mode", "REDUCE")).upper()
    reduce_ratio = float(cfg.get("counter_5m_size_ratio", 0.40))

    try:
        close_s = closed_5m["close"].astype(float)
        ef_s = closed_5m[f"ema{f_span}"].astype(float) if f"ema{f_span}" in closed_5m.columns else close_s.ewm(span=f_span, adjust=False).mean()
        es_s = closed_5m[f"ema{s_span}"].astype(float) if f"ema{s_span}" in closed_5m.columns else close_s.ewm(span=s_span, adjust=False).mean()
        ef_c, ef_p = float(ef_s.iloc[-1]), float(ef_s.iloc[-2])
        es_c, es_p = float(es_s.iloc[-1]), float(es_s.iloc[-2])
    except (KeyError, TypeError, ValueError, IndexError):
        return True, "PASS_5M_ALIGNED", 1.0, {}

    if not all(math.isfinite(v) and v > 0 for v in (ef_c, ef_p, es_c, es_p)):
        return True, "PASS_5M_ALIGNED", 1.0, {}

    spread_pct = abs(ef_c - es_c) / es_c
    slope_f = (ef_c - ef_p) / ef_p
    slope_s = (es_c - es_p) / es_p
    meta = {
        "ema_5m_fast": round(ef_c, 8),
        "ema_5m_slow": round(es_c, 8),
        "spread_pct": round(spread_pct, 6),
        "slope_fast_pct": round(slope_f, 6),
        "slope_slow_pct": round(slope_s, 6),
    }

    is_bull = (ef_c > es_c) and (spread_pct >= min_spread) and (slope_f >= min_slope) and (slope_s >= 0.0)
    is_bear = (ef_c < es_c) and (spread_pct >= min_spread) and (slope_f <= -min_slope) and (slope_s <= 0.0)
    aligned = (side_u == "LONG" and is_bull) or (side_u == "SHORT" and is_bear)

    if aligned:
        return True, "PASS_5M_ALIGNED", 1.0, meta
    if mode == "BLOCK":
        return False, "BLOCK_5M_FILTER", 0.0, meta
    return True, "REDUCE_5M_COUNTER", reduce_ratio, meta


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
