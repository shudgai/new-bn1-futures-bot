"""Build the rolling 1m projection of the 5m KC EMA20 midline."""

from __future__ import annotations

import math
from typing import Any


def rolling_mapped_5m_kc_midline(frame_1m: Any, frame_5m: Any) -> list[float | None]:
    """Project the developing 5m EMA20 onto each 1m close.

    Each 1m sample starts from the last completed 5m EMA20 and applies the
    5m EMA alpha to that minute's close. This gives the chart and entry/exit
    gates a changing intrabar 5m midline instead of a repeated staircase.
    """
    if frame_1m is None or frame_5m is None or frame_1m.empty or frame_5m.empty:
        return []
    try:
        from core.services.candle_data import closed_entry_candles
        closed_5m = closed_entry_candles(frame_5m)
    except Exception:
        return [None] * len(frame_1m)
    if closed_5m.empty or "timestamp" not in closed_5m or "kc_middle" not in closed_5m:
        return [None] * len(frame_1m)
    alpha = 2.0 / 21.0
    timestamps = [float(value) for value in closed_5m["timestamp"].tolist()]
    mids = [float(value) for value in closed_5m["kc_middle"].tolist()]
    result: list[float | None] = []
    for _, row in frame_1m.iterrows():
        try:
            stamp = float(row["timestamp"])
            close = float(row["close"])
            if stamp < 1e11:
                stamp *= 1000.0
            if not math.isfinite(stamp) or not math.isfinite(close) or close <= 0:
                result.append(None)
                continue
            bucket = int(stamp // 300_000) * 300_000
            previous = next(
                (mids[index] for index in range(len(timestamps) - 1, -1, -1)
                 if (timestamps[index] * (1000.0 if timestamps[index] < 1e11 else 1.0)) < bucket),
                None,
            )
            if previous is None or not math.isfinite(previous) or previous <= 0:
                result.append(None)
                continue
            result.append(previous + alpha * (close - previous))
        except (KeyError, TypeError, ValueError, OverflowError):
            result.append(None)
    return result


def closed_5m_exit_unlock_ema_evidence(frame_5m: Any) -> dict[str, float | int] | None:
    """Return the latest completed 5m close and configured exit-unlock EMA."""
    if frame_5m is None or getattr(frame_5m, "empty", True):
        return None
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles
        from core.config import EXIT_UNLOCK_EMA_PERIOD

        period = int(EXIT_UNLOCK_EMA_PERIOD)
        if period < 1:
            return None
        if float(getattr(frame_5m, "attrs", {}).get("timeframe_ms", 0)) != 300_000.0:
            return None
        closed = closed_entry_candles(frame_5m)
        if len(closed) < period or not {"timestamp", "close"}.issubset(closed.columns):
            return None
        stamps = pd.to_numeric(closed["timestamp"], errors="coerce")
        closes = pd.to_numeric(closed["close"], errors="coerce")
        stamps_ms = stamps.where(stamps >= 1e11, stamps * 1000.0)
        if (
            stamps_ms.isna().any()
            or closes.isna().any()
            or not all(math.isfinite(float(value)) for value in (*stamps_ms, *closes))
            or not stamps_ms.is_monotonic_increasing
            or (stamps_ms.diff().iloc[1:] != 300_000.0).any()
            or (closes <= 0).any()
        ):
            return None
        ema = closes.ewm(span=period, adjust=False).mean()
        close = float(closes.iloc[-1])
        value = float(ema.iloc[-1])
        bar_id = int(stamps_ms.iloc[-1])
        if not all(math.isfinite(item) and item > 0 for item in (close, value)) or bar_id <= 0:
            return None
        return {
            "bar_id": bar_id,
            "closed_at_ms": bar_id + 300_000,
            "close": close,
            "ema": value,
            "ema_period": period,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def rolling_mapped_5m_exit_unlock_ema(frame_1m: Any, frame_5m: Any) -> list[float | None]:
    """Map the completed 5m exit-unlock EMA to each 1m candle."""
    if frame_1m is None or frame_5m is None or frame_1m.empty or frame_5m.empty:
        return []
    try:
        import pandas as pd
        from core.services.candle_data import closed_entry_candles
        from core.config import EXIT_UNLOCK_EMA_PERIOD

        period = int(EXIT_UNLOCK_EMA_PERIOD)
        if period < 1:
            return [None] * len(frame_1m)
        if float(getattr(frame_5m, "attrs", {}).get("timeframe_ms", 0)) != 300_000.0:
            return [None] * len(frame_1m)
        closed_5m = closed_entry_candles(frame_5m)
        if len(closed_5m) < period or not {"timestamp", "close"}.issubset(closed_5m.columns):
            return [None] * len(frame_1m)
        stamps = pd.to_numeric(closed_5m["timestamp"], errors="coerce")
        closes = pd.to_numeric(closed_5m["close"], errors="coerce")
        stamps_ms = stamps.where(stamps >= 1e11, stamps * 1000.0)
        if (
            stamps_ms.isna().any()
            or closes.isna().any()
            or not all(math.isfinite(float(value)) for value in (*stamps_ms, *closes))
            or (stamps_ms.diff().iloc[1:] != 300_000.0).any()
            or (closes <= 0).any()
        ):
            return [None] * len(frame_1m)
        ema_values = closes.ewm(span=period, adjust=False).mean().tolist()
        closed_times = stamps_ms.tolist()
        result: list[float | None] = []
        for _, row in frame_1m.iterrows():
            try:
                stamp = float(row["timestamp"])
                stamp_ms = stamp * 1000.0 if stamp < 1e11 else stamp
                if not math.isfinite(stamp_ms) or stamp_ms <= 0:
                    result.append(None)
                    continue
                one_minute_close_ms = stamp_ms + 60_000
                value = next(
                    (ema_values[index] for index in range(len(closed_times) - 1, -1, -1)
                     if closed_times[index] + 300_000 <= one_minute_close_ms),
                    None,
                )
                result.append(
                    float(value) if value is not None and math.isfinite(float(value)) else None,
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                result.append(None)
        return result
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return [None] * len(frame_1m)


def latest_closed_mapped_5m_midline_slope(frame_1m: Any) -> dict[str, Any] | None:
    """Return the newest closed 1m sample and preceding mapped 5m-mid slope."""
    try:
        from core.services.candle_data import closed_entry_candles
        closed = closed_entry_candles(frame_1m)
        if len(closed) < 2 or "mapped_5m_kc_middle" not in closed.columns:
            return None
        previous, current = closed.iloc[-2], closed.iloc[-1]
        previous_id = float(previous["timestamp"])
        current_id = float(current["timestamp"])
        if previous_id < 1e11:
            previous_id *= 1000.0
        if current_id < 1e11:
            current_id *= 1000.0
        previous_mid = float(previous["mapped_5m_kc_middle"])
        current_mid = float(current["mapped_5m_kc_middle"])
        close_1m = float(current["close"])
        if (
            not all(math.isfinite(v) and v > 0 for v in
                    (previous_id, current_id, previous_mid, current_mid, close_1m))
            or current_id - previous_id != 60_000
        ):
            return None
        return {
            "previous_bar_id": int(previous_id),
            "current_bar_id": int(current_id),
            "previous_m5_mid": previous_mid,
            "current_m5_mid": current_mid,
            "slope": current_mid - previous_mid,
            "close_1m": close_1m,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None


def lobster_mapped_5m_entry_evidence(
    frame_1m: Any, quote: float, side: str | None = None,
    *, max_outer_extension_atr: float = 0.5,
) -> dict[str, Any] | None:
    """Validate Lobster's symmetric 3-closed-minute mapped-midline entry."""
    try:
        from core.services.candle_data import closed_entry_candles

        if frame_1m is None or frame_1m.empty:
            return None
        frame_5m = (getattr(frame_1m, "attrs", {}) or {}).get("df_5m")
        if "mapped_5m_kc_middle" not in frame_1m.columns:
            mapped = rolling_mapped_5m_kc_midline(frame_1m, frame_5m)
            if len(mapped) != len(frame_1m):
                return None
            frame_1m["mapped_5m_kc_middle"] = mapped
        closed = closed_entry_candles(frame_1m)
        if len(closed) < 3:
            return None
        rows = closed.iloc[-3:]
        stamps = [float(value) for value in rows["timestamp"]]
        stamps = [value * 1000.0 if value < 1e11 else value for value in stamps]
        mids = [float(value) for value in rows["mapped_5m_kc_middle"]]
        if (
            not all(math.isfinite(value) and value > 0 for value in (*stamps, *mids))
            or stamps[1] - stamps[0] != 60_000
            or stamps[2] - stamps[1] != 60_000
        ):
            return None
        direction = (
            "LONG" if mids[2] > mids[1] > mids[0]
            else "SHORT" if mids[2] < mids[1] < mids[0]
            else None
        )
        requested = str(side or direction or "").upper()
        if direction is None or requested != direction:
            return None
        current = rows.iloc[-1]
        close = float(current["close"])
        mid_1m = float(current.get("kc_middle", current.get("ema_20")))
        price = float(quote)
        if not all(math.isfinite(value) and value > 0 for value in (close, mid_1m, price)):
            return None
        if requested == "LONG":
            if close <= mid_1m or close <= mids[2] or price <= mid_1m or price <= mids[2]:
                return None
        elif close >= mid_1m or close >= mids[2] or price >= mid_1m or price >= mids[2]:
            return None

        latest_5m = None
        if frame_5m is not None and not getattr(frame_5m, "empty", True):
            latest_5m = frame_5m.iloc[-1]
        if latest_5m is None:
            return None
        upper = float(latest_5m.get("kc_upper"))
        lower = float(latest_5m.get("kc_lower"))
        atr = float(latest_5m.get("atr", latest_5m.get("ATR")))
        if not all(math.isfinite(value) and value > 0 for value in (upper, lower, atr)) or upper <= lower:
            return None
        extension = (
            max(0.0, close - upper) if requested == "LONG"
            else max(0.0, lower - close)
        )
        if extension > max_outer_extension_atr * atr and not math.isclose(
            extension, max_outer_extension_atr * atr, rel_tol=1e-12, abs_tol=0.0,
        ):
            return None

        history = [float(value) for value in closed["mapped_5m_kc_middle"]]
        desired = 1 if requested == "LONG" else -1
        run = 1
        for left, right in zip(reversed(history[:-1]), reversed(history[1:])):
            delta = right - left
            if delta * desired <= 0:
                break
            run += 1
        return {
            "valid": True,
            "direction": requested,
            "turn_age_1m_bars": min(run, 3),
            "directional_run_1m_bars": run,
            "bar_id": int(stamps[-1]),
            "close_1m": close,
            "kc_middle_1m": mid_1m,
            "kc_middle_5m": mids[2],
            "kc_upper_5m": upper,
            "kc_lower_5m": lower,
            "atr_5m": atr,
            "extension_5m_atr": extension / atr,
            "mapped_5m_samples": mids,
        }
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None
