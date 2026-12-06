"""Persisted post-exit authorization shared by paper and demo accounts."""

import math
from typing import Any, Optional

from core.config import CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK, REENTRY_COOLDOWN_BARS


def post_exit_reentry_problem(
    account: Any,
    symbol: str,
    side: str,
    frame: Any,
    quote: float,
) -> Optional[str]:
    """Return a veto reason or None; all timing is measured on closed bars."""
    trades = getattr(account, "trades", [])
    last_trade = getattr(account, "last_closed_trades", {}).get(symbol)
    if not isinstance(last_trade, dict):
        last_trade = next((
            trade for trade in trades
            if trade.get("symbol") == symbol
            and str(trade.get("action") or "").upper().startswith("CLOSE_")
        ), None)
    if not isinstance(last_trade, dict):
        return None

    from core.services.candle_data import closed_entry_candles
    closed = closed_entry_candles(frame)
    if closed.empty or "timestamp" not in closed.columns:
        return "POST_EXIT_REENTRY_CLOSED_BARS_UNAVAILABLE"
    timeframe_ms = getattr(frame, "attrs", {}).get("timeframe_ms", 60_000)
    try:
        timeframe_ms = float(timeframe_ms)
        bar_ms = float(closed.iloc[-1]["timestamp"])
        if bar_ms < 1e11:
            bar_ms *= 1000.0
        exit_ts = float(
            last_trade.get("timestamp_ms")
            or last_trade.get("id")
            or getattr(account, "last_closed_at", {}).get(symbol)
            or 0.0
        )
        if 0 < exit_ts < 1e11:
            exit_ts *= 1000.0
    except (TypeError, ValueError, OverflowError):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"
    if not (math.isfinite(timeframe_ms) and timeframe_ms > 0 and math.isfinite(bar_ms) and bar_ms > 0 and math.isfinite(exit_ts) and exit_ts > 0):
        return "POST_EXIT_REENTRY_TIMESTAMP_INVALID"

    exit_bar = math.floor(exit_ts / timeframe_ms) * timeframe_ms
    bars_after_exit = int(max(0.0, (bar_ms - exit_bar) // timeframe_ms))
    if bars_after_exit < 1:
        return "POST_EXIT_REENTRY_SAME_BAR_BLOCKED"
    # The post-exit state is transient. After ten closed 1m bars, let the ordinary
    # entry funnel evaluate a fresh setup instead of carrying stale exit state forever.
    confirmation_window = max(10, CONFIRM_CLOSE_BARS, MID_SLOPE_LOOKBACK)
    if bars_after_exit > confirmation_window:
        return None

    from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
    reason = str(last_trade.get("reason") or "")
    closed_side = str(last_trade.get("side") or "").upper()
    side = str(side or "").upper()
    if is_profit_lock_reason(reason) and side == closed_side:
        if bars_after_exit < REENTRY_COOLDOWN_BARS:
            return f"PROFIT_LOCK_REENTRY_COOLDOWN ({bars_after_exit}/{REENTRY_COOLDOWN_BARS})"
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "PROFIT_LOCK_REENTRY_STRUCTURE_DATA_INVALID"
        if not MasterGateFunnel.is_profit_lock_reentry(snapshot, side):
            return "PROFIT_LOCK_REENTRY_TREND_OR_PULLBACK_INVALID"
    elif side != closed_side:
        # Stop, manual and trend exits never authorize an unconfirmed reversal.
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            snapshot = market_snapshot_from_frame(frame, symbol, float(quote))
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            return "REVERSAL_CONFIRMATION_DATA_INVALID"
        if not MasterGateFunnel.is_confirmed_reversal(snapshot, side):
            return "REVERSAL_CONFIRMATION_PENDING"
    return None


def evaluate_post_exit_5m_reentry_gate(
    *,
    state_machine: Any,
    target_side: str,
    frame_1m: Any = None,
    frame_5m: Any = None,
    frame_15m: Any = None,
    current_1m_bar_ms: Optional[int] = None,
    signal_bar_ms: Optional[int] = None,
) -> tuple[bool, str, dict]:
    """平倉後重新開倉的獨立 5M/15M 結構防護閘門（防止使用舊訊號、防止追單與立即反手）。

    強制檢查項目：
    1. 舊訊號失效：訊號來源 K 棒時間戳必須嚴格晚於平倉時所屬 1M K 棒。
    2. 同向接回使用平倉後的新 1M 訊號；反向進場仍須等待新的完整 5M K 棒。
    3. 同向防追單：
       - SHORT 平倉後，若 5M 正在強力反彈，即使 15M 仍偏空也不得追空；須等 5M 回調結束且重新出現空頭結構。
       - LONG 平倉後，若 5M 正在強力下跌，即使 15M 仍偏多也不得追多；須等 5M 下跌結束且重新出現多頭結構。
    4. 反手防立即進場：
       - SHORT 平倉後轉 LONG，須 5M 已收盤確認多頭結構，且 15M 不再強力支持空頭（或已有空頭衰竭/反轉證據）。
       - LONG 平倉後轉 SHORT 完全對稱。
    """
    side = str(target_side or "").upper()
    if side not in ("LONG", "SHORT"):
        return False, "POST_EXIT_5M_INVALID_SIDE", {}

    last_closed_side_raw = getattr(state_machine, "last_closed_side", None)
    last_closed_side = str(getattr(last_closed_side_raw, "value", last_closed_side_raw) or "").upper()
    if last_closed_side not in ("LONG", "SHORT"):
        # 尚未有平倉紀錄，無需受平倉後重開門檻限制
        return True, "NO_PRIOR_CLOSE_RECORD", {}

    last_exit_1m_ms = int(getattr(state_machine, "last_exit_candle_ts", 0) or 0)
    last_exit_ts_ms = int(getattr(state_machine, "last_closed_timestamp_ms", 0) or 0)
    last_exit_5m_ms = int(getattr(state_machine, "last_exit_5m_bar_ms", 0) or 0)
    if last_exit_5m_ms <= 0 and last_exit_ts_ms > 0:
        last_exit_5m_ms = (last_exit_ts_ms // 300_000) * 300_000

    # 1. 檢查舊訊號是否失效（同 1M K 棒或訊號早於平倉時間）
    effective_1m_ms = int(current_1m_bar_ms or 0)
    if effective_1m_ms <= 0 and frame_1m is not None and hasattr(frame_1m, "empty") and not frame_1m.empty:
        try:
            ts_val = float(frame_1m.iloc[-1]["timestamp"])
            effective_1m_ms = int(ts_val * 1000.0 if ts_val < 1e11 else ts_val)
        except Exception:
            effective_1m_ms = 0

    if last_exit_1m_ms > 0 and effective_1m_ms > 0 and effective_1m_ms <= last_exit_1m_ms:
        return False, "BLOCKED_SAME_1M_BAR_POST_EXIT", {
            "effective_1m_ms": effective_1m_ms,
            "last_exit_1m_ms": last_exit_1m_ms,
        }

    if signal_bar_ms is not None and signal_bar_ms > 0:
        sig_ms = int(signal_bar_ms * 1000.0 if signal_bar_ms < 1e11 else signal_bar_ms)
        if last_exit_ts_ms > 0 and sig_ms <= last_exit_ts_ms:
            return False, "BLOCKED_STALE_PRE_EXIT_SIGNAL", {
                "signal_bar_ms": sig_ms,
                "last_exit_timestamp_ms": last_exit_ts_ms,
            }
    else:
        return False, "BLOCKED_POST_EXIT_SIGNAL_TIMESTAMP_MISSING", {}

    # 2. 解析 5M / 15M 已收盤結構（只看平倉後形成的完整 5M K 棒）
    from core.services.exits.htf_two_stage_exit import _resolve_5m_15m_metrics
    m5, m15 = _resolve_5m_15m_metrics(frame_1m, frame_5m=frame_5m, frame_15m=frame_15m)
    if m5 is None:
        return False, "BLOCKED_POST_EXIT_5M_DATA_UNAVAILABLE", {}

    bar_5m_ms = 0
    try:
        raw_5m_ts = m5.get("bar_ts")
        if raw_5m_ts is not None:
            ts_f = float(raw_5m_ts)
            bar_5m_ms = int(ts_f * 1000.0 if ts_f < 1e11 else ts_f)
    except Exception:
        bar_5m_ms = 0

    # 若無法從 5M bar_ts 取得，退一步以 effective_1m_ms // 300_000 * 300_000 推算當前已完成的 5M 週期
    if bar_5m_ms <= 0 and effective_1m_ms > 0:
        # 已完成的上一根 5M K 棒開盤時間 = ((effective_1m_ms // 300_000) - 1) * 300_000
        bar_5m_ms = ((effective_1m_ms // 300_000) - 1) * 300_000

    # 3. 同方向重新進場：嚴禁在 5M 反向動能尚未結束時追單
    if side == last_closed_side:
        if side == "SHORT":
            # SHORT 平倉後，若 5M 正在強力反彈（綠 K 且收於中軌或 MA5 上方，或連兩根反彈抬高），不得追空
            strong_5m_rebound = (
                (m5["close"] > m5["open"] and m5["close"] > m5["mid"])
                or (m5["close"] > m5["open"] and m5["prev_close"] > m5["prev_open"] and m5["close"] > m5["prev_close"])
                or (m5["ma5"] > m5["prev_ma5"] and m5["close"] > m5["ma5"])
            )
            if strong_5m_rebound:
                return False, "BLOCKED_SHORT_CHASE_DURING_5M_REBOUND", {
                    "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
                }
            # 必須重新出現有效空頭結構（5M 收盤在中軌或 MA5 之下且收黑陰線，或中軌下行且收盤受壓）
            bear_structure_ok = (m5["close"] < m5["open"]) and (m5["close"] <= m5["mid"] or m5["close"] <= m5["ma5"])
            if not bear_structure_ok:
                return False, "BLOCKED_WAIT_5M_BEAR_REENTRY_STRUCTURE", {
                    "5m_close": m5["close"], "5m_open": m5["open"], "5m_mid": m5["mid"],
                }
        else:
            # LONG 平倉後，若 5M 正在強力下跌，不得追多
            strong_5m_drop = (
                (m5["close"] < m5["open"] and m5["close"] < m5["mid"])
                or (m5["close"] < m5["open"] and m5["prev_close"] < m5["prev_open"] and m5["close"] < m5["prev_close"])
                or (m5["ma5"] < m5["prev_ma5"] and m5["close"] < m5["ma5"])
            )
            if strong_5m_drop:
                return False, "BLOCKED_LONG_CHASE_DURING_5M_DROP", {
                    "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
                }
            bull_structure_ok = (m5["close"] > m5["open"]) and (m5["close"] >= m5["mid"] or m5["close"] >= m5["ma5"])
            if not bull_structure_ok:
                return False, "BLOCKED_WAIT_5M_BULL_REENTRY_STRUCTURE", {
                    "5m_close": m5["close"], "5m_open": m5["open"], "5m_mid": m5["mid"],
                }
        if m15 is None:
            return False, "BLOCKED_POST_EXIT_15M_DATA_UNAVAILABLE", {}
        if side == "LONG":
            m15_supports_side = (
                m15["slope_curr"] > 0
                and m15["ma5"] >= m15["prev_ma5"]
                and m15["ma15"] >= m15["prev_ma15"]
                and m15["close"] > m15["mid"]
                and m15["close"] >= m15["ma5"]
            )
        else:
            m15_supports_side = (
                m15["slope_curr"] < 0
                and m15["ma5"] <= m15["prev_ma5"]
                and m15["ma15"] <= m15["prev_ma15"]
                and m15["close"] < m15["mid"]
                and m15["close"] <= m15["ma5"]
            )
        if not m15_supports_side:
            return False, "BLOCKED_POST_EXIT_15M_DIRECTION_UNSUPPORTED", {
                "15m_slope": m15["slope_curr"],
                "15m_close": m15["close"],
                "15m_mid": m15["mid"],
            }
        return True, "PERMIT_POST_EXIT_SAME_SIDE_REENTRY", {
            "bar_5m_ms": bar_5m_ms,
            "last_exit_5m_ms": last_exit_5m_ms,
        }

    # 4. 反手開立相反方向：須 5M 完整收盤確認新結構，且 15M 不再明確強力支持原持倉方向
    if last_exit_5m_ms > 0 and bar_5m_ms <= last_exit_5m_ms:
        return False, "BLOCKED_WAIT_NEW_5M_CANDLE_AFTER_EXIT", {
            "bar_5m_ms": bar_5m_ms,
            "last_exit_5m_ms": last_exit_5m_ms,
        }
    if side == "LONG":
        m5_bull_confirmed = (m5["close"] > m5["open"]) and (m5["close"] > m5["mid"]) and (m5["ma5"] > m5["prev_ma5"])
        if not m5_bull_confirmed:
            return False, "BLOCKED_FLIP_WAIT_5M_BULL_CONFIRM", {
                "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
            }
        if m15 is not None:
            p15_strong_bear = (
                m15["slope_curr"] < 0
                and m15["ma5"] <= m15["prev_ma5"]
                and m15["ma15"] <= m15["prev_ma15"]
                and m15["close"] < m15["mid"]
                and m15["close"] <= m15["ma5"]
            )
            if p15_strong_bear:
                return False, "BLOCKED_FLIP_15M_STILL_STRONG_BEAR", {}
    else:
        m5_bear_confirmed = (m5["close"] < m5["open"]) and (m5["close"] < m5["mid"]) and (m5["ma5"] < m5["prev_ma5"])
        if not m5_bear_confirmed:
            return False, "BLOCKED_FLIP_WAIT_5M_BEAR_CONFIRM", {
                "5m_close": m5["close"], "5m_mid": m5["mid"], "5m_ma5": m5["ma5"],
            }
        if m15 is not None:
            p15_strong_bull = (
                m15["slope_curr"] > 0
                and m15["ma5"] >= m15["prev_ma5"]
                and m15["ma15"] >= m15["prev_ma15"]
                and m15["close"] > m15["mid"]
                and m15["close"] >= m15["ma5"]
            )
            if p15_strong_bull:
                return False, "BLOCKED_FLIP_15M_STILL_STRONG_BULL", {}

    return True, "PERMIT_POST_EXIT_OPPOSITE_ENTRY", {"bar_5m_ms": bar_5m_ms}

