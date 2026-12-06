"""大週期三態分類 Gate — HTF Regime Gate

依據 15m 大週期的「黑線（EMA40）」與「紅線（EMA15 / MA15）」相對關係，
明確切分三種市場狀態，徹底解決震盪期大亂開問題。

三態定義：
  BULLISH  — 多頭趨勢：EMA15 高於 EMA40 且向上發散，收盤站穩 EMA15 上方
  BEARISH  — 空頭趨勢：EMA15 低於 EMA40 且向下發散，收盤位於 EMA15 下方
  CHOP     — 震盪 / 糾結：EMA15 與 EMA40 走平、距離過近或反覆交叉

Gate 一票否決規則（VETO）：
  CHOP 狀態時，Python Gate 嚴禁開任何新倉（禁開多、禁開空）。
  BULLISH 狀態時，嚴禁開空。
  BEARISH 狀態時，嚴禁開多。
"""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("uvicorn.error")

# ── 可調參數 ────────────────────────────────────────────────────────────────
# EMA15 與 EMA40 最小發散幅度（相對 EMA40 的比例），低於此值視為走平 / 糾結
MIN_DIVERGE_RATIO: float = 0.0003      # EMA15 vs EMA40 差距至少 0.03% 才算發散

# KC 通道位置：距下軌的比例 < 此值 → 禁止開空（地板追空）
# 距上軌的比例 < 此值 → 禁止開多（天花板追多）
MIN_ROOM_TO_RAIL_FEE_MULTIPLIER: float = 3.0   # 至少大於雙邊手續費 3 倍
TAKER_FEE_RATE: float = 0.0004                   # 單邊 0.04%
DOUBLE_FEE_PCT: float = TAKER_FEE_RATE * 2        # 雙邊 0.08%
MIN_ROOM_PCT: float = DOUBLE_FEE_PCT * MIN_ROOM_TO_RAIL_FEE_MULTIPLIER  # ≈ 0.24%
LOBSTER_MIN_ROOM_PCT: float = DOUBLE_FEE_PCT  # 0.08%, fee-aware relaxed in-channel room
LOBSTER_MAX_OUTER_EXTENSION_ATR: float = 2.5
LOBSTER_MAX_MA5_DISTANCE_ATR: float = 1.0
TARGET_MEME_MIN_ROOM_PCT: float = LOBSTER_MIN_ROOM_PCT
QUOTE_CLOCK_SKEW_TOLERANCE_SECONDS: float = 2.0
# ────────────────────────────────────────────────────────────────────────────


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _finite_row_value(row: Any, names: Tuple[str, ...]) -> Optional[float]:
    """Read one scalar field without truth-testing pandas objects or NaN values."""
    for name in names:
        try:
            value = float(row.get(name))
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value):
            return value
    return None


def _target_meme_closed_1m_inputs(
    frame: Any,
    side: str,
    current_price: Any,
    quote_timestamp: Any,
) -> Tuple[Optional[Dict[str, float]], str]:
    """Validate fresh quote and aligned indicators on the latest closed 1m bar."""
    try:
        price = float(current_price)
    except (TypeError, ValueError, OverflowError):
        return None, "LOBSTER_PEPE_INVALID_QUOTE"
    if not math.isfinite(price) or price <= 0:
        return None, "LOBSTER_PEPE_INVALID_QUOTE"
    try:
        quote_ts = float(quote_timestamp)
        if quote_ts > 1e11:
            quote_ts /= 1000.0
        quote_age = time.time() - quote_ts
    except (TypeError, ValueError, OverflowError):
        return None, "LOBSTER_PEPE_QUOTE_TIMESTAMP_UNAVAILABLE"
    if (
        not math.isfinite(quote_age)
        or not -QUOTE_CLOCK_SKEW_TOLERANCE_SECONDS <= quote_age <= 5.0
    ):
        return None, "LOBSTER_PEPE_STALE_QUOTE"

    attrs = getattr(frame, "attrs", {})
    try:
        interval = float(attrs.get("timeframe_ms"))
        snapshot_ms = float(attrs.get("snapshot_ms"))
        snapshot_age_ms = time.time() * 1000.0 - snapshot_ms
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None, "LOBSTER_PEPE_1M_INDICATORS_STALE"
    if (
        interval != 60_000
        or not math.isfinite(snapshot_ms)
        or not 0 <= snapshot_age_ms <= 180_000
    ):
        return None, "LOBSTER_PEPE_1M_INDICATORS_STALE"

    try:
        from core.services.candle_data import closed_entry_candles
        closed = closed_entry_candles(frame)
    except Exception:
        return None, "LOBSTER_PEPE_1M_INDICATORS_UNAVAILABLE"
    if len(closed) < 2:
        return None, "LOBSTER_PEPE_1M_INDICATORS_UNAVAILABLE"
    previous, current = closed.iloc[-2], closed.iloc[-1]
    required = {
        "kc_upper": _finite_row_value(current, ("kc_upper",)),
        "kc_lower": _finite_row_value(current, ("kc_lower",)),
        "atr": _finite_row_value(current, ("atr", "ATR")),
        "ma5": _finite_row_value(current, ("ma5", "MA5")),
        "ma5_prev": _finite_row_value(previous, ("ma5", "MA5")),
        "timestamp": _finite_row_value(current, ("timestamp",)),
        "previous_timestamp": _finite_row_value(previous, ("timestamp",)),
    }
    if any(value is None for value in required.values()):
        return None, "LOBSTER_PEPE_1M_INDICATORS_UNAVAILABLE"
    values = {key: float(value) for key, value in required.items()}
    if (
        values["kc_upper"] <= values["kc_lower"]
        or values["atr"] <= 0
        or values["ma5"] <= 0
        or values["ma5_prev"] <= 0
    ):
        return None, "LOBSTER_PEPE_1M_INDICATORS_INVALID"
    if values["timestamp"] - values["previous_timestamp"] != 60_000:
        return None, "LOBSTER_PEPE_1M_INDICATORS_TIMESTAMP_MISMATCH"
    latest_closed_ms = values["timestamp"] + interval
    if latest_closed_ms > snapshot_ms or snapshot_ms - latest_closed_ms > 120_000:
        return None, "LOBSTER_PEPE_1M_INDICATORS_STALE"

    ma5_delta = values["ma5"] - values["ma5_prev"]
    if (side == "LONG" and ma5_delta <= 0) or (side == "SHORT" and ma5_delta >= 0):
        return None, "LOBSTER_PEPE_MA5_OPPOSITE_DIRECTION"
    if (side == "LONG" and price <= values["ma5"]) or (
        side == "SHORT" and price >= values["ma5"]
    ):
        return None, "LOBSTER_PEPE_MA5_PRICE_SIDE_MISMATCH"
    ma5_distance_atr = abs(price - values["ma5"]) / values["atr"]
    if not math.isfinite(ma5_distance_atr) or ma5_distance_atr > LOBSTER_MAX_MA5_DISTANCE_ATR:
        return None, "LOBSTER_PEPE_MA5_DISTANCE_EXCEEDED"

    rail = values["kc_upper"] if side == "LONG" else values["kc_lower"]
    extension_atr = max(0.0, (price - rail) / values["atr"] if side == "LONG"
                        else (rail - price) / values["atr"])
    if not math.isfinite(extension_atr):
        return None, "LOBSTER_PEPE_1M_INDICATORS_INVALID"
    values.update({
        "price": price,
        "extension_atr": extension_atr,
        "ma5_distance_atr": ma5_distance_atr,
    })
    return values, ""


def _lobster_htf_regime(
    df_15m: Any, df_5m: Any, df_1m: Any,
) -> Tuple[str, str, Dict[str, Any]]:
    """Lobster-only EMA20/KC regime based exclusively on confirmed 15m/5m bars."""
    attrs = getattr(df_1m, "attrs", {})
    if not isinstance(attrs, dict):
        attrs = {}
    frame_15m = df_15m if df_15m is not None else attrs.get("df_15m")
    frame_5m = df_5m if df_5m is not None else attrs.get("df_5m")
    try:
        from core.services.candle_data import closed_entry_candles
        closed_15m = closed_entry_candles(frame_15m)
        closed_5m = closed_entry_candles(frame_5m)
    except Exception:
        return "UNKNOWN", "LOBSTER_HTF_CLOSED_DATA_UNAVAILABLE", {}
    if len(closed_15m) < 2 or len(closed_5m) < 2:
        return "UNKNOWN", "LOBSTER_HTF_CLOSED_DATA_UNAVAILABLE", {}

    previous_15m, current_15m = closed_15m.iloc[-2], closed_15m.iloc[-1]
    previous_5m, current_5m = closed_5m.iloc[-2], closed_5m.iloc[-1]
    close_15m = _finite_row_value(current_15m, ("close",))
    open_15m = _finite_row_value(current_15m, ("open",))
    high_15m = _finite_row_value(current_15m, ("high",))
    low_15m = _finite_row_value(current_15m, ("low",))
    ema20_now = _finite_row_value(current_15m, ("ema20", "ema_20"))
    ema20_prev = _finite_row_value(previous_15m, ("ema20", "ema_20"))
    kc15_now = _finite_row_value(current_15m, ("kc_middle", "ema_20", "ema20"))
    kc15_prev = _finite_row_value(previous_15m, ("kc_middle", "ema_20", "ema20"))
    kc5_now = _finite_row_value(current_5m, ("kc_middle", "ema_20", "ema20"))
    kc5_prev = _finite_row_value(previous_5m, ("kc_middle", "ema_20", "ema20"))
    close_5m = _finite_row_value(current_5m, ("close",))
    upper = _finite_row_value(current_15m, ("kc_upper",))
    lower = _finite_row_value(current_15m, ("kc_lower",))
    atr = _finite_row_value(current_15m, ("atr",))
    ema20_slope = (
        ema20_now - ema20_prev
        if ema20_now is not None and ema20_prev is not None else None
    )
    if ema20_slope is not None and not math.isfinite(ema20_slope):
        ema20_slope = None

    details: Dict[str, Any] = {
        "15m_closed_close": close_15m,
        "15m_closed_open": open_15m,
        "15m_closed_high": high_15m,
        "15m_closed_low": low_15m,
        "15m_ema20": ema20_now,
        "15m_ema20_prev": ema20_prev,
        "15m_ema20_slope": ema20_slope,
        "5m_kc_middle": kc5_now,
        "5m_kc_middle_prev": kc5_prev,
        "5m_gate_dir": "UNKNOWN",
        "kc_middle": kc15_now if kc15_now is not None else 0.0,
        "kc_upper": upper if upper is not None else 0.0,
        "kc_lower": lower if lower is not None else 0.0,
        "atr": atr if atr is not None else 0.0,
    }

    if (close_5m is not None and close_5m > 0
            and kc5_now is not None and kc5_now > 0
            and kc5_prev is not None and kc5_prev > 0
            and kc5_now > kc5_prev and close_5m > kc5_now):
        details["5m_gate_dir"] = "BULLISH"
    elif (close_5m is not None and close_5m > 0
            and kc5_now is not None and kc5_now > 0
            and kc5_prev is not None and kc5_prev > 0
            and kc5_now < kc5_prev and close_5m < kc5_now):
        details["5m_gate_dir"] = "BEARISH"
    else:
        details["5m_gate_dir"] = "NEUTRAL"

    ema20_valid = (
        close_15m is not None and close_15m > 0
        and ema20_now is not None and ema20_prev is not None and ema20_slope is not None
        and ema20_now > 0 and ema20_prev > 0
    )
    if ema20_valid:
        slope = ema20_slope
        wick_only_cross = (
            open_15m is not None and high_15m is not None and low_15m is not None
            and (
                (close_15m < ema20_now and open_15m < ema20_now and high_15m > ema20_now)
                or (close_15m > ema20_now and open_15m > ema20_now and low_15m < ema20_now)
            )
        )
        if wick_only_cross:
            state, reason = "NEUTRAL", "LOBSTER_EMA20_WICK_ONLY_CROSS"
        elif close_15m > ema20_now and slope >= 0 and details["5m_gate_dir"] == "BULLISH":
            state, reason = "BULLISH", "LOBSTER_EMA20_CLOSED_UP_AND_5M_BULLISH"
        elif close_15m < ema20_now and slope <= 0 and details["5m_gate_dir"] == "BEARISH":
            state, reason = "BEARISH", "LOBSTER_EMA20_CLOSED_DOWN_AND_5M_BEARISH"
        else:
            state, reason = "NEUTRAL", "LOBSTER_EMA20_OR_5M_DIRECTION_NOT_ALIGNED"
    else:
        # Cold-start fallback: closed KC middle slope plus close-side, still
        # requiring the independent 5m KC direction to agree.
        kc_wick_only_cross = (
            close_15m is not None and open_15m is not None
            and high_15m is not None and low_15m is not None
            and kc15_now is not None
            and (
                (close_15m < kc15_now and open_15m < kc15_now and high_15m > kc15_now)
                or (close_15m > kc15_now and open_15m > kc15_now and low_15m < kc15_now)
            )
        )
        if kc_wick_only_cross:
            state, reason = "NEUTRAL", "LOBSTER_KC_FALLBACK_WICK_ONLY_CROSS"
        elif (close_15m is not None and close_15m > 0
                and kc15_now is not None and kc15_now > 0
                and kc15_prev is not None and kc15_prev > 0
                and kc15_now > kc15_prev and close_15m > kc15_now
                and details["5m_gate_dir"] == "BULLISH"):
            state, reason = "BULLISH", "LOBSTER_EMA20_MISSING_KC_FALLBACK_BULLISH"
        elif (close_15m is not None and close_15m > 0
                and kc15_now is not None and kc15_now > 0
                and kc15_prev is not None and kc15_prev > 0
                and kc15_now < kc15_prev and close_15m < kc15_now
                and details["5m_gate_dir"] == "BEARISH"):
            state, reason = "BEARISH", "LOBSTER_EMA20_MISSING_KC_FALLBACK_BEARISH"
        else:
            state, reason = "NEUTRAL", "LOBSTER_EMA20_MISSING_KC_FALLBACK_UNCONFIRMED"

    logger.info(
        "HTF_REGIME symbol=龙虾/USDT 15m_closed_close=%s 15m_EMA20=%s "
        "15m_EMA20_slope=%s 5m_gate_dir=%s HTF_REGIME=%s BLOCK_REASON=%s",
        details["15m_closed_close"], details["15m_ema20"],
        details["15m_ema20_slope"], details["5m_gate_dir"], state,
        "NONE" if state in {"BULLISH", "BEARISH"} else reason,
    )
    return state, reason, details


def classify_htf_three_state(
    df_15m: Any = None,
    df_5m: Any = None,
    df_1m: Any = None,
    *,
    symbol: Any = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """依據 15m 大週期判斷市場三態。

    Args:
        df_15m: 15m DataFrame（優先使用，含 close, ma15/EMA15, ema40/ma40, kc_middle 欄位）
        df_5m:  5m DataFrame（次要，當 15m 資料不足時降級使用）
        df_1m:  1m DataFrame 中的 attrs.df_15m / attrs.df_5m 也可以

    Returns:
        (state, reason, details)
        state: "BULLISH" | "BEARISH" | "CHOP" | "UNKNOWN"
        reason: 人類可讀的日誌原因
        details: 指標快照 dict
    """
    resolved_symbol = symbol
    if resolved_symbol is None:
        attrs = getattr(df_1m, "attrs", {})
        resolved_symbol = attrs.get("symbol") if isinstance(attrs, dict) else None
    try:
        from core.symbol_aliases import is_lobster_symbol
        if is_lobster_symbol(resolved_symbol):
            return _lobster_htf_regime(df_15m, df_5m, df_1m)
    except ImportError:
        pass

    # ── 嘗試取得 15m 資料 ──
    frame = _resolve_htf_frame(df_15m, df_5m, df_1m)
    if frame is None or len(frame) < 2:
        return "UNKNOWN", "HTF_DATA_UNAVAILABLE", {}

    # keep_live=True feeds include the forming 5m/15m candle. Regime state must
    # use the same confirmed bars as the directional entry and exit gates;
    # otherwise one partial candle can label a healthy macro trend as CHOP.
    try:
        from core.services.candle_data import closed_entry_candles

        frame = closed_entry_candles(frame)
    except Exception:
        return "UNKNOWN", "HTF_CLOSED_DATA_UNAVAILABLE", {}
    if frame is None or len(frame) < 2:
        return "UNKNOWN", "HTF_CLOSED_DATA_UNAVAILABLE", {}

    curr = frame.iloc[-1]
    prev = frame.iloc[-2]

    close     = _safe_float(curr.get("close"))
    ema15_now = _safe_float(curr.get("ma15") or curr.get("ema15") or curr.get("kc_middle"))
    ema15_pre = _safe_float(prev.get("ma15") or prev.get("ema15") or prev.get("kc_middle"))
    ema40_now = _safe_float(curr.get("ema40") or curr.get("ma40"))
    ema40_pre = _safe_float(prev.get("ema40") or prev.get("ma40"))
    kc_mid    = _safe_float(curr.get("kc_middle"))
    kc_upper  = _safe_float(curr.get("kc_upper"))
    kc_lower  = _safe_float(curr.get("kc_lower"))
    atr       = _safe_float(curr.get("atr"))

    details = {
        "close": close,
        "ema15": ema15_now,
        "ema15_prev": ema15_pre,
        "ema40": ema40_now,
        "ema40_prev": ema40_pre,
        "kc_middle": kc_mid,
        "kc_upper": kc_upper,
        "kc_lower": kc_lower,
        "atr": atr,
    }

    # ── EMA40（黑線）不可用 → 降級用 KC 中軌判斷 ──
    if ema40_now <= 0:
        # 無 EMA40：用已收線 KC 中軌方向與收盤所在側確認趨勢。
        # 不再額外要求 MA15 必須位於 KC 中軌同側；MA15/KC 的交叉
        # 會讓清楚的 KC 趨勢被錯判為 CHOP，造成方向候選無法通過 HTF Gate。
        kc_mid_pre = _safe_float(prev.get("kc_middle"))
        kc_slope = kc_mid - kc_mid_pre if kc_mid_pre > 0 else 0.0
        if kc_slope > 0 and close > kc_mid:
            return "BULLISH", "EMA40_MISSING_KC_SLOPE_UP:BULLISH", details
        if kc_slope < 0 and close < kc_mid:
            return "BEARISH", "EMA40_MISSING_KC_SLOPE_DOWN:BEARISH", details
        return "CHOP", "EMA40_MISSING_KC_FLAT:CHOP", details

    # ── 計算 EMA15 vs EMA40 發散程度 ──
    spread = ema15_now - ema40_now
    spread_ratio = abs(spread) / max(ema40_now, 1e-9)
    is_diverged = spread_ratio >= MIN_DIVERGE_RATIO

    ema15_slope = ema15_now - ema15_pre  # 紅線斜率
    ema40_slope = ema40_now - ema40_pre  # 黑線斜率

    details.update({
        "spread": spread,
        "spread_ratio": round(spread_ratio, 6),
        "is_diverged": is_diverged,
        "ema15_slope": ema15_slope,
        "ema40_slope": ema40_slope,
    })

    # ── CHOP 判斷（走平 / 糾結）──
    if not is_diverged:
        reason = (
            f"[禁開: 大週期均線糾結] EMA15={ema15_now:.6f} ≈ EMA40={ema40_now:.6f} "
            f"spread_ratio={spread_ratio:.4%} < {MIN_DIVERGE_RATIO:.4%}"
        )
        logger.info("🚫 %s", reason)
        return "CHOP", reason, details

    # ── BULLISH 判斷 ──
    # 多頭：EMA15 > EMA40（紅線在黑線上方發散），且 EMA15 斜率向上，且收盤站穩 EMA15
    if spread > 0 and ema15_slope >= 0:
        if close >= ema15_now:
            reason = (
                f"[大週期多頭] EMA15({ema15_now:.6f}) > EMA40({ema40_now:.6f}) "
                f"斜率向上={ema15_slope:.6f} close={close:.6f} ≥ EMA15"
            )
            return "BULLISH", reason, details
        else:
            # 收盤跌破 EMA15 → 趨勢仍在但收盤偏弱，仍保持多頭但需謹慎
            reason = (
                f"[大週期多頭弱勢] EMA15 > EMA40 但 close({close:.6f}) < EMA15({ema15_now:.6f})"
            )
            return "BULLISH", reason, details

    # ── BEARISH 判斷 ──
    # 空頭：EMA15 < EMA40（紅線在黑線下方發散），且 EMA15 斜率向下，且收盤位於 EMA15 下方
    if spread < 0 and ema15_slope <= 0:
        if close <= ema15_now:
            reason = (
                f"[大週期空頭] EMA15({ema15_now:.6f}) < EMA40({ema40_now:.6f}) "
                f"斜率向下={ema15_slope:.6f} close={close:.6f} ≤ EMA15"
            )
            return "BEARISH", reason, details
        else:
            reason = (
                f"[大週期空頭弱勢] EMA15 < EMA40 但 close({close:.6f}) > EMA15({ema15_now:.6f})"
            )
            return "BEARISH", reason, details

    # ── 發散但方向不一致（EMA15 vs EMA40 交叉中）→ CHOP ──
    reason = (
        f"[禁開: 大週期均線交叉中] EMA15={ema15_now:.6f} EMA40={ema40_now:.6f} "
        f"spread={spread:.6f} slope={ema15_slope:.6f}"
    )
    logger.info("🚫 %s", reason)
    return "CHOP", reason, details


def evaluate_htf_regime_entry_gate(
    side: str,
    df_15m: Any = None,
    df_5m: Any = None,
    df_1m: Any = None,
    current_price: float = 0.0,
    symbol: Any = None,
    current_price_timestamp: Any = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """開倉前的大週期三態 Gate 審查。

    Args:
        side: "LONG" | "SHORT"
        df_15m, df_5m, df_1m: K 線資料
        current_price: 當前即時報價（用於位置過濾）

    Returns:
        (allowed, reason, details)
        allowed=False 表示一票否決，禁止開倉。
    """
    side = str(side or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "HTF_REGIME_GATE_INVALID_SIDE", {}

    state, state_reason, details = classify_htf_three_state(
        df_15m, df_5m, df_1m, symbol=symbol,
    )
    details["htf_state"] = state
    details["htf_state_reason"] = state_reason
    try:
        from core.symbol_aliases import is_lobster_symbol, normalize_symbol
        lobster = is_lobster_symbol(symbol)
        target_meme = lobster or normalize_symbol(symbol) in {
            "1000PEPE/USDT", "1000PEPE/USDT:USDT", "1000PEPEUSDT",
        }
    except ImportError:
        lobster = False
        target_meme = False

    early_turn_aligned = False
    if lobster and state == "NEUTRAL":
        # Closed 5m alignment may lead while 15m is neutral, but an explicitly
        # opposing 15m KC/MA structure still blocks entry.
        try:
            from core.gates.htf_trend_lock import (
                _is_htf_early_turn_aligned,
                _resolve_pairs,
            )
            pairs = _resolve_pairs(df_1m, df_5m, df_15m)
            early_turn_aligned = _is_htf_early_turn_aligned(pairs, side)
        except Exception:
            early_turn_aligned = False
    details["early_turn_aligned"] = early_turn_aligned

    target_meme_inputs: Optional[Dict[str, float]] = None
    # ── CHOP → 禁止所有開倉 ──
    if state == "CHOP" or (state == "NEUTRAL" and not early_turn_aligned):
        prefix = "大週期中性等待" if state == "NEUTRAL" else "大週期震盪/糾結"
        reason = f"[禁開: {prefix}] {state_reason}"
        if lobster:
            logger.info(
                "HTF_REGIME_BLOCK symbol=龙虾/USDT side=%s 15m_closed_close=%s "
                "15m_EMA20=%s 15m_EMA20_slope=%s 5m_gate_dir=%s "
                "HTF_REGIME=%s BLOCK_REASON=%s",
                side, details.get("15m_closed_close"), details.get("15m_ema20"),
                details.get("15m_ema20_slope"), details.get("5m_gate_dir"),
                state, reason,
            )
        logger.info("🚫 HTF_REGIME_GATE VETO side=%s reason=%s", side, reason)
        return False, reason, details

    if state == "UNKNOWN":
        # HTF-Only 模式：大週期資料不足時嚴格 Fail-Closed，禁止小週期偷開倉
        reason = f"[禁開: 大週期資料不足] {state_reason}"
        logger.info("🚫 HTF_REGIME_GATE VETO side=%s reason=%s", side, reason)
        return False, reason, details

    # ── 順勢鐵律：BULLISH 禁開空，BEARISH 禁開多 ──
    if state == "BULLISH" and side == "SHORT":
        reason = f"[禁開: 大週期多頭趨勢，禁止開空] {state_reason}"
        if lobster:
            logger.info(
                "HTF_REGIME_BLOCK symbol=龙虾/USDT side=%s 15m_closed_close=%s "
                "15m_EMA20=%s 15m_EMA20_slope=%s 5m_gate_dir=%s "
                "HTF_REGIME=%s BLOCK_REASON=%s",
                side, details.get("15m_closed_close"), details.get("15m_ema20"),
                details.get("15m_ema20_slope"), details.get("5m_gate_dir"),
                state, reason,
            )
        logger.info("🚫 HTF_REGIME_GATE VETO side=SHORT on BULLISH state")
        return False, reason, details

    if state == "BEARISH" and side == "LONG":
        reason = f"[禁開: 大週期空頭趨勢，禁止開多] {state_reason}"
        if lobster:
            logger.info(
                "HTF_REGIME_BLOCK symbol=龙虾/USDT side=%s 15m_closed_close=%s "
                "15m_EMA20=%s 15m_EMA20_slope=%s 5m_gate_dir=%s "
                "HTF_REGIME=%s BLOCK_REASON=%s",
                side, details.get("15m_closed_close"), details.get("15m_ema20"),
                details.get("15m_ema20_slope"), details.get("5m_gate_dir"),
                state, reason,
            )
        logger.info("🚫 HTF_REGIME_GATE VETO side=LONG on BEARISH state")
        return False, reason, details

    if target_meme:
        target_meme_inputs, input_reason = _target_meme_closed_1m_inputs(
            df_1m, side, current_price, current_price_timestamp,
        )
        if target_meme_inputs is None:
            details["block_reason"] = input_reason
            logger.info(
                "MEME_KC_EXTENSION_BLOCK symbol=%s side=%s reason=%s",
                symbol, side, input_reason,
            )
            return False, input_reason, details
        details.update({
            "1m_closed_timestamp": target_meme_inputs["timestamp"],
            "1m_kc_upper": target_meme_inputs["kc_upper"],
            "1m_kc_lower": target_meme_inputs["kc_lower"],
            "1m_atr": target_meme_inputs["atr"],
            "1m_ma5": target_meme_inputs["ma5"],
            "1m_ma5_distance_atr": target_meme_inputs["ma5_distance_atr"],
            "kc_extension_atr": target_meme_inputs["extension_atr"],
            "kc_extension_tier": (
                "NORMAL" if target_meme_inputs["extension_atr"] <= 2.0
                else "WARNING" if target_meme_inputs["extension_atr"] <= LOBSTER_MAX_OUTER_EXTENSION_ATR
                else "BLOCKED"
            ),
        })
        if target_meme_inputs["extension_atr"] > LOBSTER_MAX_OUTER_EXTENSION_ATR:
            reason = "LOBSTER_PEPE_KC_EXTENSION_BLOCKED"
            details["block_reason"] = reason
            logger.info(
                "MEME_KC_EXTENSION_BLOCK symbol=%s side=%s extension_atr=%.6f max_atr=%.2f",
                symbol, side, target_meme_inputs["extension_atr"],
                LOBSTER_MAX_OUTER_EXTENSION_ATR,
            )
            return False, reason, details
        if target_meme_inputs["extension_atr"] > 2.0:
            logger.warning(
                "MEME_KC_EXTENSION_WARNING symbol=%s side=%s extension_atr=%.6f max_atr=%.2f",
                symbol, side, target_meme_inputs["extension_atr"],
                LOBSTER_MAX_OUTER_EXTENSION_ATR,
            )

    # ── 位置過濾：禁止在天花板追多 / 地板追空 ──
    if current_price > 0:
        kc_upper = details.get("kc_upper", 0.0)
        kc_lower = details.get("kc_lower", 0.0)
        kc_mid   = details.get("kc_middle", 0.0)

        if kc_upper > 0 and kc_lower > 0:
            channel_width = kc_upper - kc_lower
            if channel_width > 0:
                min_room_pct = TARGET_MEME_MIN_ROOM_PCT if target_meme else MIN_ROOM_PCT
                lobster_breakout_ok = bool(
                    target_meme_inputs is not None
                    and target_meme_inputs["extension_atr"] > 0
                )
                breakout_extension = (
                    target_meme_inputs["extension_atr"] * target_meme_inputs["atr"]
                    if lobster_breakout_ok and target_meme_inputs is not None else 0.0
                )
                ma5_distance = (
                    target_meme_inputs["ma5_distance_atr"] * target_meme_inputs["atr"]
                    if target_meme_inputs is not None else 0.0
                )
                if side == "LONG":
                    room_pct = (kc_upper - current_price) / max(current_price, 1e-9)
                    if room_pct < min_room_pct and not lobster_breakout_ok:
                        reason = (
                            f"[禁開: 天花板追多] 距 KC 上軌 {room_pct:.3%} < 最低要求 {min_room_pct:.3%}"
                        )
                        logger.info("🚫 HTF_REGIME_GATE CEILING_BLOCK side=LONG room=%.4f%%", room_pct * 100)
                        return False, reason, details
                    if lobster_breakout_ok:
                        logger.info(
                            "LOBSTER_CHASE_RELAXED side=LONG extension_atr=%.3f ma5_distance_atr=%.3f",
                            target_meme_inputs["extension_atr"] if target_meme_inputs else 0.0,
                            target_meme_inputs["ma5_distance_atr"] if target_meme_inputs else 0.0,
                        )

                if side == "SHORT":
                    room_pct = (current_price - kc_lower) / max(current_price, 1e-9)
                    if room_pct < min_room_pct and not lobster_breakout_ok:
                        reason = (
                            f"[禁開: 地板追空] 距 KC 下軌 {room_pct:.3%} < 最低要求 {min_room_pct:.3%}"
                        )
                        logger.info("🚫 HTF_REGIME_GATE FLOOR_BLOCK side=SHORT room=%.4f%%", room_pct * 100)
                        return False, reason, details
                    if lobster_breakout_ok:
                        logger.info(
                            "LOBSTER_CHASE_RELAXED side=SHORT extension_atr=%.3f ma5_distance_atr=%.3f",
                            target_meme_inputs["extension_atr"] if target_meme_inputs else 0.0,
                            target_meme_inputs["ma5_distance_atr"] if target_meme_inputs else 0.0,
                        )

    # ── 通過所有檢查 ──
    reason = f"[大週期 Gate 通過] state={state} side={side}"
    logger.debug("✅ HTF_REGIME_GATE PASS side=%s state=%s", side, state)
    return True, reason, details


def is_htf_holding_lock_active(
    position_side: str,
    df_15m: Any = None,
    df_5m: Any = None,
    df_1m: Any = None,
    *,
    symbol: Any = None,
) -> Tuple[bool, str]:
    """持倉期間：判斷大週期趨勢是否仍與持倉方向一致，決定是否屏蔽小週期平倉訊號。

    Returns:
        (should_block_ltf_exit, reason)
        True  → 大週期仍支持，強制屏蔽小週期平倉訊號
        False → 大週期已轉向或走平，允許觸發平倉
    """
    side = str(position_side or "").upper()
    state, reason, _ = classify_htf_three_state(
        df_15m, df_5m, df_1m, symbol=symbol,
    )

    if state == "UNKNOWN":
        return False, "HTF_HOLDING_LOCK_UNKNOWN_DATA"

    if side == "LONG" and state == "BULLISH":
        return True, f"[阻擋平多: 大週期仍多頭，忽略小週期死叉] {reason}"

    if side == "SHORT" and state == "BEARISH":
        return True, f"[阻擋平空: 大週期仍空頭，忽略小週期金叉] {reason}"

    return False, f"[大週期趨勢已改變] state={state} side={side} 允許平倉"


def _resolve_htf_frame(df_15m: Any, df_5m: Any, df_1m: Any) -> Optional[Any]:
    """優先取 15m DataFrame，次取 5m，最後從 1m attrs 嘗試。"""
    # 直接傳入的 15m
    if df_15m is not None:
        try:
            if not df_15m.empty and len(df_15m) >= 2:
                return df_15m
        except AttributeError:
            pass

    # 嘗試從 1m attrs 取
    if df_1m is not None:
        attrs = getattr(df_1m, "attrs", {}) or {}
        if isinstance(attrs, dict):
            df15 = attrs.get("df_15m")
            if df15 is not None:
                try:
                    if not df15.empty and len(df15) >= 2:
                        return df15
                except AttributeError:
                    pass
            df5 = attrs.get("df_5m")
            if df5 is not None:
                try:
                    if not df5.empty and len(df5) >= 2:
                        return df5
                except AttributeError:
                    pass

    # 直接傳入的 5m
    if df_5m is not None:
        try:
            if not df_5m.empty and len(df_5m) >= 2:
                return df_5m
        except AttributeError:
            pass

    return None
