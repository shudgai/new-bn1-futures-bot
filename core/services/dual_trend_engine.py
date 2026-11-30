"""Deterministic Dual-Trend Trading Decision Engine (5x Leverage Perpetuals).

Implements:
- Section 0: Safety valves, position-state guards, external risk locks.
- Section 1: 15m bias, 5m structure, 3m/1m trigger.
- Section 2: Position rules (1.2% hard SL, 5m+3m trend_reversal, 6x5m time_stop,
             >=0.8% take_profit protection, floating-profit half-position ADD).
- Section 3: Flat rules (Stage A consolidation/SL cooldown/loss-streak,
             Stage B reversal golden window <= 5x3m bars, Stage C pullback re-entry <= 2,
             Stage D extreme deviation > 1.5x KC width).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from core.services.technical_indicators import compute_keltner_channels


def compute_ema(series: pd.Series, span: int) -> pd.Series:
    return series.astype(float).ewm(span=span, adjust=False).mean()


def compute_adx(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    if df is None or len(df) < period + 2:
        return None
    try:
        from core.services.low_latency_exit import _compute_adx_series

        adx_s = _compute_adx_series(
            df["high"].astype(float),
            df["low"].astype(float),
            df["close"].astype(float),
            period=period,
        )
        val = float(adx_s.iloc[-1])
        return val if math.isfinite(val) else None
    except Exception:
        return None


def resample_1m_to_tf(df_1m: pd.DataFrame, interval_ms: int) -> pd.DataFrame:
    """Aggregate only complete, UTC-aligned 1m candles into confirmed timeframe bars."""
    if df_1m is None or df_1m.empty:
        return pd.DataFrame()
    if interval_ms < 60_000 or interval_ms % 60_000:
        return pd.DataFrame()
    work = df_1m.copy()
    ts_col = "timestamp" if "timestamp" in work.columns else "time"
    if ts_col not in work.columns:
        return pd.DataFrame()
    if not {"open", "high", "low", "close"}.issubset(work.columns):
        return pd.DataFrame()

    ts_vals = pd.to_numeric(work[ts_col], errors="coerce")
    if ts_vals.isna().any() or not np.isfinite(ts_vals.to_numpy(dtype=float)).all():
        return pd.DataFrame()
    if float(ts_vals.max()) < 1e11:
        ts_vals = ts_vals * 1000.0
    ts_vals = ts_vals.round().astype("int64")
    if ts_vals.duplicated().any():
        return pd.DataFrame()

    work["_source_timestamp"] = ts_vals
    work["_bucket"] = (ts_vals // interval_ms) * interval_ms
    if "is_closed" in work.columns:
        closed_values = work["is_closed"]
        if not closed_values.map(lambda value: isinstance(value, (bool, np.bool_))).all():
            return pd.DataFrame()
        work["_source_closed"] = closed_values.astype(bool)
    else:
        work["_source_closed"] = bool(df_1m.attrs.get("is_closed_only", False))

    expected_count = interval_ms // 60_000
    records = []
    for bucket, group in work.groupby("_bucket", sort=True):
        group = group.sort_values("_source_timestamp")
        expected = np.arange(
            bucket,
            bucket + interval_ms,
            60_000,
            dtype=np.int64,
        )
        timestamps = group["_source_timestamp"].to_numpy(dtype=np.int64)
        numeric_ohlc = group[["open", "high", "low", "close"]].apply(
            pd.to_numeric, errors="coerce"
        )
        ohlc_values = numeric_ohlc.to_numpy(dtype=float)
        ohlc_valid = bool(
            np.isfinite(ohlc_values).all()
            and (ohlc_values > 0).all()
            and (numeric_ohlc["high"] >= numeric_ohlc[["open", "close"]].max(axis=1)).all()
            and (numeric_ohlc["low"] <= numeric_ohlc[["open", "close"]].min(axis=1)).all()
            and (numeric_ohlc["high"] >= numeric_ohlc["low"]).all()
        )
        complete = (
            len(group) == expected_count
            and np.array_equal(timestamps, expected)
            and bool(group["_source_closed"].all())
            and ohlc_valid
        )
        row = {
            "timestamp": int(bucket),
            "open": numeric_ohlc["open"].iloc[0],
            "high": numeric_ohlc["high"].max(),
            "low": numeric_ohlc["low"].min(),
            "close": numeric_ohlc["close"].iloc[-1],
            "is_closed": bool(complete),
            "data_quality": (
                "VALID" if complete else
                "INVALID_DATA" if not ohlc_valid else
                "INCOMPLETE"
            ),
        }
        if "volume" in group.columns:
            volume = pd.to_numeric(group["volume"], errors="coerce")
            row["volume"] = volume.sum(min_count=expected_count)
            if volume.isna().any() or (volume < 0).any():
                row["data_quality"] = "INVALID_DATA"
                row["is_closed"] = False
        records.append(row)

    df_tf = pd.DataFrame.from_records(records)
    df_tf.attrs["timeframe_ms"] = interval_ms
    df_tf.attrs["is_closed_only"] = False
    return enrich_indicators(df_tf)


def resample_1m_to_3m(df_1m: pd.DataFrame) -> pd.DataFrame:
    """Resample complete 1m candles into 3m bars with canonical KC indicators."""
    return resample_1m_to_tf(df_1m, 180_000)


def enrich_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Enrich OHLC data and always recompute KC from the canonical formula."""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    if "ma5" not in out.columns:
        out["ma5"] = close.rolling(5, min_periods=1).mean()
    if "ma15" not in out.columns:
        out["ma15"] = close.rolling(15, min_periods=1).mean()
    if "ema13" not in out.columns:
        out["ema13"] = compute_ema(close, 13)
    if "ema40" not in out.columns:
        out["ema40"] = compute_ema(close, 40)
    kc = compute_keltner_channels(out)
    out["atr"] = kc["atr"]
    out["kc_middle"] = kc["kc_middle"]
    out["kc_upper"] = kc["kc_upper"]
    out["kc_lower"] = kc["kc_lower"]
    return out


def _hold(
    regime: str,
    bias_15m: str,
    struct_5m: str,
    trigger_3m: str,
    reasoning: str,
    re_entry_count: int = 0,
    confidence: float = 0.0,
) -> Dict[str, Any]:
    return {
        "market_regime": regime,
        "multi_timeframe_analysis": {
            "15m_bias": bias_15m,
            "5m_structure": struct_5m,
            "3m_1m_trigger": trigger_3m,
        },
        "decision": {
            "action": "HOLD",
            "position_size_ratio": 0.0,
            "exit_reason": "none",
            "re_entry_count_in_wave": re_entry_count,
            "defense_level": 0.0,
            "stop_loss_price": 0.0,
            "confidence": confidence,
            "invalidation_reason": "none",
        },
        "reasoning": reasoning,
    }


def evaluate_dual_trend_decision(
    *,
    position_side: str,
    position_size_ratio: float = 0.0,
    entry_price: float = 0.0,
    current_price: float = 0.0,
    peak_favorable_pct: float = 0.0,
    held_5m_bars: int = 0,
    df_15m: Optional[pd.DataFrame] = None,
    df_5m: Optional[pd.DataFrame] = None,
    df_3m: Optional[pd.DataFrame] = None,
    df_1m: Optional[pd.DataFrame] = None,
    disable_long: bool = False,
    disable_short: bool = False,
    close_only: bool = False,
    data_stale: bool = False,
    last_exit_reason: str = "none",
    bars_since_exit_3m: int = 999,
    consecutive_losses: int = 0,
    re_entry_count_in_wave: int = 0,
    profit_lock_triggered: bool = False,
    swing_high: float = 0.0,
    swing_low: float = 0.0,
) -> Dict[str, Any]:
    """Evaluate deterministic dual-trend decision and return strict JSON-compatible dict."""
    side = str(position_side or "FLAT").upper()
    if side not in ("FLAT", "LONG", "SHORT"):
        side = "FLAT"

    # ── Section 0: Safety valves ──
    if data_stale or current_price <= 0:
        return _hold("CONSOLIDATION", "數據異常", "數據異常", "數據延遲/異常", "數據時間戳延遲或報價無效，強制 HOLD。")

    if df_3m is None or df_3m.empty:
        df_3m = resample_1m_to_3m(df_1m) if df_1m is not None else pd.DataFrame()
    else:
        df_3m = enrich_indicators(df_3m)
    if df_5m is None or df_5m.empty:
        df_5m = resample_1m_to_tf(df_1m, 300_000) if df_1m is not None else pd.DataFrame()
    else:
        df_5m = enrich_indicators(df_5m)
    if df_15m is None or df_15m.empty:
        df_15m = resample_1m_to_tf(df_1m, 900_000) if df_1m is not None else pd.DataFrame()
    else:
        df_15m = enrich_indicators(df_15m)

    # Extreme spike check on latest 1m/3m (> 4x ATR and unclosed)
    for ltf in (df_1m, df_3m):
        if ltf is not None and len(ltf) >= 2:
            last_bar = ltf.iloc[-1]
            atr_v = float(ltf["atr"].iloc[-2]) if "atr" in ltf.columns else 0.0
            rng = abs(float(last_bar["high"]) - float(last_bar["low"]))
            is_closed = bool(last_bar.get("is_closed", True))
            if atr_v > 0 and rng > 4.0 * atr_v and not is_closed:
                return _hold("CONSOLIDATION", "暫停", "暫停", "極端插針 > 4x ATR", "最新小週期出現 > 4 倍 ATR 未收盤極端插針，強制 HOLD。")

    # Basic 15m/5m/3m summaries
    b15 = df_15m.iloc[-1] if len(df_15m) >= 1 else None
    b5 = df_5m.iloc[-1] if len(df_5m) >= 1 else None
    b5_prev = df_5m.iloc[-2] if len(df_5m) >= 2 else b5
    b3 = df_3m.iloc[-1] if len(df_3m) >= 1 else None
    b3_prev = df_3m.iloc[-2] if len(df_3m) >= 2 else b3

    bias_15m = "15m 資料不足"
    regime = "CONSOLIDATION"
    if b15 is not None:
        c15, ma15_15 = float(b15["close"]), float(b15["ma15"])
        if c15 > ma15_15:
            bias_15m = f"15m 價格({c15:.6f})位於 MA15({ma15_15:.6f})之上"
            regime = "UPTREND"
        elif c15 < ma15_15:
            bias_15m = f"15m 價格({c15:.6f})位於 MA15({ma15_15:.6f})之下"
            regime = "DOWNTREND"
        else:
            bias_15m = "15m 走平"

    struct_5m = "5m 資料不足"
    if b5 is not None:
        struct_5m = f"5m close={float(b5['close']):.6f} EMA13={float(b5['ema13']):.6f} MA15={float(b5['ma15']):.6f}"
    trigger_3m = "3m 資料不足"
    if b3 is not None:
        trigger_3m = f"3m close={float(b3['close']):.6f} MA5={float(b3['ma5']):.6f} KC_mid={float(b3['kc_middle']):.6f}"

    # ── 大週期三態 CHOP 一票否決（開倉前）────────────────────────────────────────
    # 只在嘗試開倉（side 為 None / 未指定持倉方向）時才觸發；持倉中不阻斷。
    if side is None:
        try:
            from core.gates.htf_regime_gate import classify_htf_three_state
            _htf_state, _htf_reason, _ = classify_htf_three_state(df_15m, df_5m, df_1m)
            if _htf_state == "CHOP":
                return _hold(
                    "CONSOLIDATION",
                    bias_15m,
                    struct_5m,
                    trigger_3m,
                    f"[禁開: HTF_REGIME_GATE CHOP] {_htf_reason}",
                    re_entry_count_in_wave,
                )
        except Exception:
            pass  # Fail-open：若 Gate 資料不足，繼續下方原有判斷
    # ─────────────────────────────────────────────────────────────────────────────

    # ── Section 2: In-position rules ──
    if side in ("LONG", "SHORT"):
        sign = 1.0 if side == "LONG" else -1.0
        adverse_pct = sign * (entry_price - current_price) / entry_price * 100.0 if entry_price > 0 else 0.0
        favorable_pct = -adverse_pct
        close_action = "CLOSE_LONG" if side == "LONG" else "CLOSE_SHORT"

        # 2.1 Hard Stop Loss (>= 1.2% adverse or break swing high/low right after entry)
        hard_sl_hit = adverse_pct >= 1.2
        if not hard_sl_hit and held_5m_bars <= 2:
            if side == "LONG" and swing_low > 0 and current_price < swing_low:
                hard_sl_hit = True
            elif side == "SHORT" and swing_high > 0 and current_price > swing_high:
                hard_sl_hit = True
        if hard_sl_hit:
            return {
                "market_regime": regime,
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": close_action, "position_size_ratio": 0.0, "exit_reason": "stop_loss",
                    "re_entry_count_in_wave": re_entry_count_in_wave, "defense_level": entry_price,
                    "stop_loss_price": current_price, "confidence": 0.95, "invalidation_reason": "none",
                },
                "reasoning": f"觸發硬停損（反向波動 {adverse_pct:.2f}% >= 1.2% 或跌破前低/突破前高），立即市價平倉。",
            }

        # 2.2 5m Structure Breakdown + 3m 2-bar MA5 + KC_mid flat/turn -> trend_reversal
        if b5 is not None and b5_prev is not None and len(df_3m) >= 2:
            kc5_slope = float(b5["kc_middle"]) - float(b5_prev["kc_middle"])
            c5, ema13_5, ma15_5 = float(b5["close"]), float(b5["ema13"]), float(b5["ma15"])
            r3_1, r3_2 = df_3m.iloc[-2], df_3m.iloc[-1]
            if side == "LONG":
                broke_5m = c5 < min(ema13_5, ma15_5)
                two_3m_below = float(r3_1["close"]) < float(r3_1["ma5"]) and float(r3_2["close"]) < float(r3_2["ma5"])
                if broke_5m and two_3m_below and kc5_slope <= 0:
                    return {
                        "market_regime": "REVERSAL_TO_SHORT",
                        "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                        "decision": {
                            "action": "CLOSE_LONG", "position_size_ratio": 0.0, "exit_reason": "trend_reversal",
                            "re_entry_count_in_wave": 0, "defense_level": min(ema13_5, ma15_5),
                            "stop_loss_price": 0.0, "confidence": 0.90, "invalidation_reason": "none",
                        },
                        "reasoning": "5m 收盤跌破 EMA13/MA15 且 3m 連 2 根站不回 MA5、KC 中軌走平下彎，觸發 trend_reversal 平多。",
                    }
            else:
                broke_5m = c5 > max(ema13_5, ma15_5)
                two_3m_above = float(r3_1["close"]) > float(r3_1["ma5"]) and float(r3_2["close"]) > float(r3_2["ma5"])
                if broke_5m and two_3m_above and kc5_slope >= 0:
                    return {
                        "market_regime": "REVERSAL_TO_LONG",
                        "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                        "decision": {
                            "action": "CLOSE_SHORT", "position_size_ratio": 0.0, "exit_reason": "trend_reversal",
                            "re_entry_count_in_wave": 0, "defense_level": max(ema13_5, ma15_5),
                            "stop_loss_price": 0.0, "confidence": 0.90, "invalidation_reason": "none",
                        },
                        "reasoning": "5m 收盤站上 EMA13/MA15 且 3m 連 2 根站穩 MA5、KC 中軌走平上彎，觸發 trend_reversal 平空。",
                    }

        # 2.3 Time Stop (> 6 5m bars, peak < 0.5%, 3m breaks MA15 or KC_mid)
        if held_5m_bars > 6 and peak_favorable_pct < 0.5 and b3 is not None:
            c3, ma15_3, kcm_3 = float(b3["close"]), float(b3["ma15"]), float(b3["kc_middle"])
            time_hit = (c3 < min(ma15_3, kcm_3)) if side == "LONG" else (c3 > max(ma15_3, kcm_3))
            if time_hit:
                return {
                    "market_regime": regime,
                    "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                    "decision": {
                        "action": close_action, "position_size_ratio": 0.0, "exit_reason": "time_stop",
                        "re_entry_count_in_wave": re_entry_count_in_wave, "defense_level": kcm_3,
                        "stop_loss_price": 0.0, "confidence": 0.85, "invalidation_reason": "none",
                    },
                    "reasoning": f"持倉已達 {held_5m_bars} 根 5m K 線且最高浮盈僅 {peak_favorable_pct:.2f}% (<0.5%)，3m 跌破/站上防線，執行 time_stop。",
                }

        # 2.4 Profit Protection (>= 0.8% peak or Net ROE profit_lock_triggered)
        if profit_lock_triggered or (peak_favorable_pct >= 0.8 and favorable_pct <= 0.05):
            return {
                "market_regime": regime,
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": close_action, "position_size_ratio": 0.0, "exit_reason": "take_profit",
                    "re_entry_count_in_wave": re_entry_count_in_wave, "defense_level": entry_price,
                    "stop_loss_price": 0.0, "confidence": 0.90, "invalidation_reason": "none",
                },
                "reasoning": "已脫離成本區（>=0.8%）且觸及保本/移動停利保護線，立即平倉鎖利。",
            }

        # 2.5 Half-position ADD (only when floating profit > 0)
        if abs(position_size_ratio - 0.5) < 1e-6 and favorable_pct > 0 and not close_only and b3 is not None:
            can_add = (side == "LONG" and not disable_long) or (side == "SHORT" and not disable_short)
            c3, ma5_3 = float(b3["close"]), float(b3["ma5"])
            if can_add and ((side == "LONG" and c3 > ma5_3) or (side == "SHORT" and c3 < ma5_3)):
                return {
                    "market_regime": regime,
                    "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                    "decision": {
                        "action": "ADD_LONG" if side == "LONG" else "ADD_SHORT",
                        "position_size_ratio": 1.0, "exit_reason": "none",
                        "re_entry_count_in_wave": re_entry_count_in_wave,
                        "defense_level": float(b3["kc_middle"]), "stop_loss_price": 0.0,
                        "confidence": 0.85,
                        "invalidation_reason": "跌破 3m KC 中軌" if side == "LONG" else "站上 3m KC 中軌",
                    },
                    "reasoning": "半倉浮盈狀態下價格回踩 3m MA5/KC 中軌不破並再次順勢啟動，補齊至全倉 1.0。",
                }

        return _hold(regime, bias_15m, struct_5m, trigger_3m, "持倉結構未破壞且未觸及停利/停損線，繼續持有。", re_entry_count_in_wave, 0.75)

    # ── Section 3: Flat state rules ──
    if close_only:
        return _hold(regime, bias_15m, struct_5m, trigger_3m, "外部風控鎖定僅限平倉（close_only），禁止開倉。", re_entry_count_in_wave)

    # Stage A1: Consolidation filter (ADX < 20)
    adx_15m = compute_adx(df_15m)
    adx_5m = compute_adx(df_5m)
    if adx_15m is not None and adx_15m < 20.0 and adx_5m is not None and adx_5m < 20.0:
        return _hold("CONSOLIDATION", bias_15m, struct_5m, trigger_3m, f"15m/5m ADX 均低於 20（15m={adx_15m:.1f}, 5m={adx_5m:.1f}），盤整過濾強制 HOLD。", re_entry_count_in_wave)

    # Stage A2: Stop-loss cooldown
    if last_exit_reason == "stop_loss" and bars_since_exit_3m < 2:
        return _hold(regime, bias_15m, struct_5m, trigger_3m, "上一筆為 stop_loss 出場，冷卻保護期內禁止立刻反手，等待 5m 突破確認。", re_entry_count_in_wave)

    # Stage D: Extreme deviation check (> 1.5x 3m KC width)
    if b3 is not None:
        kc_width_3 = max(float(b3["kc_upper"]) - float(b3["kc_lower"]), 1e-9)
        dist_ma5 = abs(current_price - float(b3["ma5"]))
        if dist_ma5 > 1.5 * kc_width_3:
            return _hold(regime, bias_15m, struct_5m, trigger_3m, "3m 價格偏離 3m MA5 超過 1.5 倍 KC 寬度（極端乖離），暫停追單。", re_entry_count_in_wave)

    # Stage B: Reversal golden window (<= 5 3m bars after trend_reversal and consecutive_losses < 2)
    in_golden_window = (last_exit_reason == "trend_reversal" and bars_since_exit_3m <= 5 and consecutive_losses < 2)
    if in_golden_window and b5 is not None and b3 is not None and b3_prev is not None:
        kc3_slope = float(b3["kc_middle"]) - float(b3_prev["kc_middle"])
        c5, ema13_5, ma15_5 = float(b5["close"]), float(b5["ema13"]), float(b5["ma15"])
        c3, ma5_3, kcm_3 = float(b3["close"]), float(b3["ma5"]), float(b3["kc_middle"])
        if c5 < min(ema13_5, ma15_5) and c3 < ma5_3 and c3 < kcm_3 and kc3_slope < 0 and not disable_short:
            ratio = 1.0 if abs(c3 - ma5_3) <= 0.5 * (float(b3["kc_upper"]) - float(b3["kc_lower"])) else 0.5
            return {
                "market_regime": "REVERSAL_TO_SHORT",
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": "OPEN_SHORT", "position_size_ratio": ratio, "exit_reason": "none",
                    "re_entry_count_in_wave": 0, "defense_level": max(ema13_5, ma15_5),
                    "stop_loss_price": round(current_price * 1.012, 8), "confidence": 0.88,
                    "invalidation_reason": "5m 收盤站回 EMA13/MA15 之上",
                },
                "reasoning": "處於 trend_reversal 後 5 根 3m 黃金窗口內，5m 破位且 3m KC 中軌向下，免等回踩直接開空。",
            }
        if c5 > max(ema13_5, ma15_5) and c3 > ma5_3 and c3 > kcm_3 and kc3_slope > 0 and not disable_long:
            ratio = 1.0 if abs(c3 - ma5_3) <= 0.5 * (float(b3["kc_upper"]) - float(b3["kc_lower"])) else 0.5
            return {
                "market_regime": "REVERSAL_TO_LONG",
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": "OPEN_LONG", "position_size_ratio": ratio, "exit_reason": "none",
                    "re_entry_count_in_wave": 0, "defense_level": min(ema13_5, ma15_5),
                    "stop_loss_price": round(current_price * 0.988, 8), "confidence": 0.88,
                    "invalidation_reason": "5m 收盤跌破 EMA13/MA15 之下",
                },
                "reasoning": "處於 trend_reversal 後 5 根 3m 黃金窗口內，5m 站上且 3m KC 中軌向上，免等回踩直接開多。",
            }

    # Stage C: Trend pullback re-entry (max 2 per wave)
    if re_entry_count_in_wave >= 2:
        return _hold(regime, bias_15m, struct_5m, trigger_3m, f"同波段順勢接回已達上限（{re_entry_count_in_wave}/2），強制 HOLD。", re_entry_count_in_wave)

    if b5 is not None and b3 is not None:
        c5, ma15_5 = float(b5["close"]), float(b5["ma15"])
        c3, ma5_3, kcm_3 = float(b3["close"]), float(b3["ma5"]), float(b3["kc_middle"])
        if regime == "UPTREND" and c5 > ma15_5 and c3 >= min(ma5_3, kcm_3) and not disable_long:
            return {
                "market_regime": "UPTREND",
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": "OPEN_LONG", "position_size_ratio": 1.0, "exit_reason": "none",
                    "re_entry_count_in_wave": re_entry_count_in_wave + 1, "defense_level": ma15_5,
                    "stop_loss_price": round(current_price * 0.988, 8), "confidence": 0.85,
                    "invalidation_reason": "5m 收盤跌破 MA15",
                },
                "reasoning": "15m/5m 維持多頭，價格於 3m 回踩支撐確認不破，執行順勢接回開多。",
            }
        if regime == "DOWNTREND" and c5 < ma15_5 and c3 <= max(ma5_3, kcm_3) and not disable_short:
            return {
                "market_regime": "DOWNTREND",
                "multi_timeframe_analysis": {"15m_bias": bias_15m, "5m_structure": struct_5m, "3m_1m_trigger": trigger_3m},
                "decision": {
                    "action": "OPEN_SHORT", "position_size_ratio": 1.0, "exit_reason": "none",
                    "re_entry_count_in_wave": re_entry_count_in_wave + 1, "defense_level": ma15_5,
                    "stop_loss_price": round(current_price * 1.012, 8), "confidence": 0.85,
                    "invalidation_reason": "5m 收盤站上 MA15",
                },
                "reasoning": "15m/5m 維持空頭，價格於 3m 反彈受阻確認不破，執行順勢接回開空。",
            }

    return _hold(regime, bias_15m, struct_5m, trigger_3m, "尚未滿足多空開倉或回踩接回條件，維持 HOLD。", re_entry_count_in_wave)
