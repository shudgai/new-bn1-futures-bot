"""5M / 15M 兩階段大週期趨勢衰竭與反轉平倉評估器（完全不使用 1M 觸發一般平倉）。

核心職責：
1. 5M 負責及早偵測原持倉方向是否衰竭、結構是否遭到破壞與是否出現有效反轉。
2. 15M 負責確認較大週期趨勢背景與原趨勢是否失去強支持／出現動能衰竭。
3. 區分「正常回調（續抱）」與「真正反轉（兩階段：衰竭預警 -> 確認反轉退出）」。
4. 重要原則：15M 不得成為延遲平倉的藉口，不要求 15M 完全反向排列才允許退出。
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger("uvicorn.error")

EXIT_REASON_HTF_TWO_STAGE_REVERSAL = "EXIT_BY_HTF_TWO_STAGE_REVERSAL"


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _resample_if_needed(df_1m: Any, tf_ms: int) -> Optional[pd.DataFrame]:
    """若未傳入 5M/15M DataFrame，嘗試從 1M DataFrame 重採樣並計算指標。"""
    if not isinstance(df_1m, pd.DataFrame) or df_1m.empty or len(df_1m) < 15:
        return None
    try:
        from core.services.dual_trend_engine import resample_1m_to_tf, enrich_indicators
        df_tf = resample_1m_to_tf(df_1m, tf_ms)
        if df_tf is not None and not df_tf.empty:
            return enrich_indicators(df_tf)
    except Exception:
        pass
    return None


def _extract_closed_bars(
    df: Any,
    min_bars: int = 3,
) -> Optional[pd.DataFrame]:
    """Use the shared finality contract; unknown or unverified bars fail closed."""
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None
    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(df)
    if len(closed) < min_bars:
        return None
    return closed


def _build_tf_metrics_from_df(df: Any) -> Optional[Dict[str, Any]]:
    """從已收盤的 DataFrame 提取最近 3 根 K 棒的斜率與結構指標。"""
    closed = _extract_closed_bars(df, min_bars=3)
    if closed is None:
        return None
    b2 = closed.iloc[-3]
    b1 = closed.iloc[-2]
    b0 = closed.iloc[-1]

    mid0 = _safe_float(b0.get("kc_middle"))
    mid1 = _safe_float(b1.get("kc_middle"))
    mid2 = _safe_float(b2.get("kc_middle"))
    ma5_0 = _safe_float(b0.get("ma5"))
    ma5_1 = _safe_float(b1.get("ma5"))
    ma15_0 = _safe_float(b0.get("ma15"))
    ma15_1 = _safe_float(b1.get("ma15"))
    close0 = _safe_float(b0.get("close"))
    open0 = _safe_float(b0.get("open"))
    close1 = _safe_float(b1.get("close"))
    open1 = _safe_float(b1.get("open"))

    if mid0 <= 0 or mid1 <= 0 or close0 <= 0:
        return None

    slope_curr = mid0 - mid1
    slope_prev = mid1 - mid2
    swing_high = None
    swing_low = None
    for index in range(len(closed) - 2, 0, -1):
        pivot = closed.iloc[index]
        left = closed.iloc[index - 1]
        right = closed.iloc[index + 1]
        pivot_high = _safe_float(pivot.get("high"))
        left_high = _safe_float(left.get("high"))
        right_high = _safe_float(right.get("high"))
        pivot_low = _safe_float(pivot.get("low"))
        left_low = _safe_float(left.get("low"))
        right_low = _safe_float(right.get("low"))
        if swing_high is None and pivot_high > left_high and pivot_high > right_high:
            swing_high = (pivot_high, pivot.get("timestamp"))
        if swing_low is None and pivot_low < left_low and pivot_low < right_low:
            swing_low = (pivot_low, pivot.get("timestamp"))
        if swing_high is not None and swing_low is not None:
            break

    return {
        "mid": mid0,
        "prev_mid": mid1,
        "slope_curr": slope_curr,
        "slope_prev": slope_prev,
        "ma5": ma5_0,
        "prev_ma5": ma5_1,
        "ma15": ma15_0,
        "prev_ma15": ma15_1,
        "close": close0,
        "open": open0,
        "prev_close": close1,
        "prev_open": open1,
        "bar_ts": b0.get("timestamp"),
        "last_confirmed_swing_high": swing_high[0] if swing_high else None,
        "last_confirmed_swing_high_ts": swing_high[1] if swing_high else None,
        "last_confirmed_swing_low": swing_low[0] if swing_low else None,
        "last_confirmed_swing_low_ts": swing_low[1] if swing_low else None,
    }


def _build_tf_metrics_from_snapshot(snap: Any) -> Optional[Dict[str, Any]]:
    """相容 htf_trend_summary 中的 snapshot dict。"""
    if not isinstance(snap, dict):
        return None
    mid = _safe_float(snap.get("mid") or snap.get("kc_middle"))
    prev_mid = _safe_float(snap.get("prev_mid") or snap.get("prev_kc_middle"))
    ma5 = _safe_float(snap.get("ma5"))
    prev_ma5 = _safe_float(snap.get("prev_ma5"))
    ma15 = _safe_float(snap.get("ma15"))
    prev_ma15 = _safe_float(snap.get("prev_ma15"))
    close = _safe_float(snap.get("close"))
    open_p = _safe_float(snap.get("open"), close)
    if mid <= 0 or prev_mid <= 0 or close <= 0:
        return None
    slope_curr = mid - prev_mid
    prev_prev_mid = _safe_float(snap.get("prev_prev_mid"))
    slope_prev = (prev_mid - prev_prev_mid) if prev_prev_mid > 0 else slope_curr
    return {
        "mid": mid,
        "prev_mid": prev_mid,
        "slope_curr": slope_curr,
        "slope_prev": slope_prev,
        "ma5": ma5,
        "prev_ma5": prev_ma5,
        "ma15": ma15,
        "prev_ma15": prev_ma15,
        "close": close,
        "open": open_p,
        "prev_close": _safe_float(snap.get("prev_close"), close),
        "prev_open": _safe_float(snap.get("prev_open"), open_p),
        "bar_ts": snap.get("timestamp") or snap.get("bar_ts"),
    }


def _resolve_5m_15m_metrics(
    frame_1m: Any,
    frame_5m: Any = None,
    frame_15m: Any = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """解析 5M 與 15M 已收盤結構指標（優先直接 DataFrame，次選 attrs 快照，最後 1M 重採樣）。"""
    attrs = getattr(frame_1m, "attrs", {}) if frame_1m is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    summary = attrs.get("htf_trend_summary") if isinstance(attrs.get("htf_trend_summary"), dict) else {}

    m5 = _build_tf_metrics_from_df(frame_5m if frame_5m is not None else attrs.get("df_5m"))
    if m5 is None and "5m" in summary:
        m5 = _build_tf_metrics_from_snapshot(summary.get("5m"))
    if m5 is None:
        m5 = _build_tf_metrics_from_df(_resample_if_needed(frame_1m, 300_000))

    m15 = _build_tf_metrics_from_df(frame_15m if frame_15m is not None else attrs.get("df_15m"))
    if m15 is None and "15m" in summary:
        m15 = _build_tf_metrics_from_snapshot(summary.get("15m"))
    if m15 is None:
        m15 = _build_tf_metrics_from_df(_resample_if_needed(frame_1m, 900_000))

    return m5, m15


def evaluate_htf_two_stage_exit(
    position: Dict[str, Any],
    frame_1m: Any = None,
    *,
    frame_5m: Any = None,
    frame_15m: Any = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """兩階段 5M/15M 趨勢衰竭與反轉平倉評估。

    Returns:
        (should_exit, reason_or_stage, details)
        - should_exit=True 時，reason_or_stage 為 EXIT_BY_HTF_TWO_STAGE_REVERSAL
        - should_exit=False 時，reason_or_stage 可能為 EXHAUSTION_WARNING / PULLBACK_HOLD / NO_DATA
    """
    side = str((position or {}).get("side") or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "INVALID_SIDE", {}

    attrs = getattr(frame_1m, "attrs", {}) if frame_1m is not None else {}
    if not isinstance(attrs, dict):
        attrs = {}
    pivot_frame_5m = frame_5m if isinstance(frame_5m, pd.DataFrame) else attrs.get("df_5m")
    if not isinstance(pivot_frame_5m, pd.DataFrame):
        pivot_frame_5m = _resample_if_needed(frame_1m, 300_000)
    if isinstance(pivot_frame_5m, pd.DataFrame):
        from core.gates.true_pivot_gate import close_5m_pivot_authority

        pivot_ok, pivot_reason, pivot_details = close_5m_pivot_authority(
            frame_1m,
            side,
            position=position,
            frame_5m=pivot_frame_5m,
        )
        if pivot_ok:
            pivot_type = "PEAK" if side == "LONG" else "VALLEY"
            return True, pivot_reason, {
                **pivot_details,
                "side": side,
                "stage": "EXIT_VALIDATED",
                "ev_5m": [f"5M_TRUE_{pivot_type}_PIVOT_CONFIRMED"],
                "ev_15m": [],
                "has_5m_strong_reversal": True,
                "has_5m_structure_break": False,
                "midline_reversed": None,
                "5m_bar_timestamp": pivot_details.get("confirm_timestamp"),
            }

    m5, m15 = _resolve_5m_15m_metrics(frame_1m, frame_5m=frame_5m, frame_15m=frame_15m)
    if m5 is None:
        return False, "HTF_TWO_STAGE_DATA_UNAVAILABLE", {"has_5m": False, "has_15m": m15 is not None}

    ev_5m: List[str] = []
    ev_15m: List[str] = []
    p15_still_strong_support = False

    if side == "SHORT":
        # ── 5M 空頭衰竭／多頭反轉證據 ──
        # 1. 5M KC 中軌下行斜率減弱或轉平/向上
        if m5["slope_curr"] >= 0:
            ev_5m.append("5M_KC_MID_FLAT_OR_UP")
        elif m5["slope_prev"] < 0 and abs(m5["slope_curr"]) < abs(m5["slope_prev"]):
            ev_5m.append("5M_KC_MID_DOWN_WEAKENING")

        # 2. 5M 出現連續收盤反彈 K 棒（近 2 根收紅陽線或收盤抬高且最新陽線）
        two_bull_bars = (m5["close"] > m5["open"]) and (m5["prev_close"] > m5["prev_open"])
        rising_closes = (m5["close"] > m5["prev_close"]) and (m5["close"] > m5["open"])
        if two_bull_bars or rising_closes:
            ev_5m.append("5M_CONSECUTIVE_BULL_REBOUND")

        # 3. 5M 收盤價重新站上 KC 中軌
        if m5["close"] > m5["mid"]:
            ev_5m.append("5M_CLOSE_ABOVE_KC_MID")

        # 4. 5M MA5 / MA15 出現有效多頭交叉或 MA5 明顯上穿拐頭
        ma_bull_cross = (m5["ma5"] > m5["ma15"]) and (m5["ma5"] > m5["prev_ma5"])
        ma5_turning_up_fast = (m5["ma5"] > m5["prev_ma5"]) and (m5["close"] > m5["ma5"]) and (m5["close"] > m5["ma15"])
        if ma_bull_cross or ma5_turning_up_fast:
            ev_5m.append("5M_MA5_MA15_BULL_STRUCTURE")

        # ── 15M 空頭動能衰竭／失去強支持證據（不要求 15M 完全反向排列）──
        if m15 is not None:
            if m15["slope_curr"] >= 0:
                ev_15m.append("15M_KC_MID_FLAT_OR_UP")
            elif m15["slope_prev"] < 0 and abs(m15["slope_curr"]) < abs(m15["slope_prev"]):
                ev_15m.append("15M_KC_MID_DOWN_WEAKENING")
            if m15["ma5"] > m15["prev_ma5"] or m15["close"] > m15["ma5"]:
                ev_15m.append("15M_MOMENTUM_EXHAUSTION_OR_REBOUND")
            if m15["close"] > m15["mid"]:
                ev_15m.append("15M_CLOSE_ABOVE_KC_MID")
            p15_still_strong_support = (
                m15["slope_curr"] < 0
                and abs(m15["slope_curr"]) >= abs(m15["slope_prev"])
                and m15["ma5"] <= m15["prev_ma5"]
                and m15["ma15"] <= m15["prev_ma15"]
                and m15["close"] < m15["mid"]
                and m15["close"] <= m15["ma5"]
            )
    else:
        # ── LONG 持倉：100% 完全鏡像對稱 ──
        # 1. 5M KC 中軌上行斜率減弱或轉平/向下
        if m5["slope_curr"] <= 0:
            ev_5m.append("5M_KC_MID_FLAT_OR_DOWN")
        elif m5["slope_prev"] > 0 and abs(m5["slope_curr"]) < abs(m5["slope_prev"]):
            ev_5m.append("5M_KC_MID_UP_WEAKENING")

        # 2. 5M 出現連續收盤下跌 K 棒
        two_bear_bars = (m5["close"] < m5["open"]) and (m5["prev_close"] < m5["prev_open"])
        falling_closes = (m5["close"] < m5["prev_close"]) and (m5["close"] < m5["open"])
        if two_bear_bars or falling_closes:
            ev_5m.append("5M_CONSECUTIVE_BEAR_DROP")

        # 3. 5M 收盤價跌破 KC 中軌
        if m5["close"] < m5["mid"]:
            ev_5m.append("5M_CLOSE_BELOW_KC_MID")

        # 4. 5M MA5 / MA15 出現有效空頭死叉或 MA5 明顯下穿拐頭
        ma_bear_cross = (m5["ma5"] < m5["ma15"]) and (m5["ma5"] < m5["prev_ma5"])
        ma5_turning_down_fast = (m5["ma5"] < m5["prev_ma5"]) and (m5["close"] < m5["ma5"]) and (m5["close"] < m5["ma15"])
        if ma_bear_cross or ma5_turning_down_fast:
            ev_5m.append("5M_MA5_MA15_BEAR_STRUCTURE")

        # ── 15M 多頭動能衰竭／失去強支持證據 ──
        if m15 is not None:
            if m15["slope_curr"] <= 0:
                ev_15m.append("15M_KC_MID_FLAT_OR_DOWN")
            elif m15["slope_prev"] > 0 and abs(m15["slope_curr"]) < abs(m15["slope_prev"]):
                ev_15m.append("15M_KC_MID_UP_WEAKENING")
            if m15["ma5"] < m15["prev_ma5"] or m15["close"] < m15["ma5"]:
                ev_15m.append("15M_MOMENTUM_EXHAUSTION_OR_DROP")
            if m15["close"] < m15["mid"]:
                ev_15m.append("15M_CLOSE_BELOW_KC_MID")
            p15_still_strong_support = (
                m15["slope_curr"] > 0
                and abs(m15["slope_curr"]) >= abs(m15["slope_prev"])
                and m15["ma5"] >= m15["prev_ma5"]
                and m15["ma15"] >= m15["prev_ma15"]
                and m15["close"] > m15["mid"]
                and m15["close"] >= m15["ma5"]
            )
    if side == "LONG":
        position_opened_at = _safe_float(
            (position or {}).get("open_timestamp_ms")
            or (position or {}).get("entry_timestamp_ms")
        )
        swing_timestamp = _safe_float(m5.get("last_confirmed_swing_low_ts"))
        if 0 < position_opened_at < 100_000_000_000:
            position_opened_at *= 1000.0
        if 0 < swing_timestamp < 100_000_000_000:
            swing_timestamp *= 1000.0
        structure_broken = bool(
            m5.get("last_confirmed_swing_low") is not None
            and swing_timestamp >= position_opened_at > 0
            and m5["close"] < float(m5["last_confirmed_swing_low"])
        )
        midline_reversed = m5["slope_curr"] < 0
        slope_weakening = (
            m5["slope_curr"] <= 0
            or (
                m5["slope_prev"] > 0
                and abs(m5["slope_curr"]) < abs(m5["slope_prev"])
            )
        )
        price_lost_midline = "5M_CLOSE_BELOW_KC_MID" in ev_5m
        momentum_evidence = (
            "5M_CONSECUTIVE_BEAR_DROP" in ev_5m
            or "5M_MA5_MA15_BEAR_STRUCTURE" in ev_5m
        )
    else:
        position_opened_at = _safe_float(
            (position or {}).get("open_timestamp_ms")
            or (position or {}).get("entry_timestamp_ms")
        )
        swing_timestamp = _safe_float(m5.get("last_confirmed_swing_high_ts"))
        if 0 < position_opened_at < 100_000_000_000:
            position_opened_at *= 1000.0
        if 0 < swing_timestamp < 100_000_000_000:
            swing_timestamp *= 1000.0
        structure_broken = bool(
            m5.get("last_confirmed_swing_high") is not None
            and swing_timestamp >= position_opened_at > 0
            and m5["close"] > float(m5["last_confirmed_swing_high"])
        )
        midline_reversed = m5["slope_curr"] > 0
        slope_weakening = (
            m5["slope_curr"] >= 0
            or (
                m5["slope_prev"] < 0
                and abs(m5["slope_curr"]) < abs(m5["slope_prev"])
            )
        )
        price_lost_midline = "5M_CLOSE_ABOVE_KC_MID" in ev_5m
        momentum_evidence = (
            "5M_CONSECUTIVE_BULL_REBOUND" in ev_5m
            or "5M_MA5_MA15_BULL_STRUCTURE" in ev_5m
        )

    has_5m_structure_break = structure_broken and price_lost_midline
    has_5m_strong_reversal = bool(
        midline_reversed and has_5m_structure_break and momentum_evidence
    )
    has_5m_reversal_candidate = bool(
        slope_weakening and price_lost_midline
        and momentum_evidence
    )

    details: Dict[str, Any] = {
        "side": side,
        "ev_5m": ev_5m,
        "ev_15m": ev_15m,
        "p15_still_strong_support": p15_still_strong_support,
        "has_5m_strong_reversal": has_5m_strong_reversal,
        "has_5m_structure_break": has_5m_structure_break,
        "midline_reversed": midline_reversed,
        "stage": "EXIT_VALIDATED" if has_5m_strong_reversal else (
            "EXIT_CANDIDATE" if has_5m_reversal_candidate else "EXIT_WATCH"
        ),
        "5m_mid_slope_curr": m5["slope_curr"],
        "5m_mid_slope_prev": m5["slope_prev"],
        "5m_bar_timestamp": m5.get("bar_ts"),
        "15m_mid_slope_curr": m15["slope_curr"] if m15 is not None else None,
        "15m_mid_slope_prev": m15["slope_prev"] if m15 is not None else None,
    }

    # ── 第二階段：確認反轉退出 ──
    # 5M 已確認反轉即可退出；15M 僅提供背景資訊，不得延遲平倉。
    if has_5m_strong_reversal:
        details["stage"] = "EXIT_VALIDATED"
        logger.info(
            "🔄 [HTF_TWO_STAGE_EXIT_CONFIRMED] symbol=%s side=%s 5m=%s 15m=%s",
            (position or {}).get("symbol", "?"), side, ev_5m, ev_15m,
        )
        return True, EXIT_REASON_HTF_TWO_STAGE_REVERSAL, details

    # ── 第一階段：5M 趨勢衰退候選 ──
    if has_5m_reversal_candidate:
        details["stage"] = "EXIT_CANDIDATE"
        logger.info(
            "⚠️ [HTF_TWO_STAGE_EXHAUSTION_WARNING] symbol=%s side=%s 5m=%s 15m=%s p15_strong=%s",
            (position or {}).get("symbol", "?"), side, ev_5m, ev_15m, p15_still_strong_support,
        )
        return False, "EXIT_CANDIDATE", details

    # ── 正常回調：續抱 ──
    details["stage"] = "EXIT_WATCH"
    return False, "PULLBACK_HOLD", details
