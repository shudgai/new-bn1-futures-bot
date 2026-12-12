"""Fail-closed shared entry verification immediately before opening exposure."""
import asyncio
import math
import os
import time
import logging
import hashlib

import numpy as np

from core.gates.breakout_continuation_entry_gate import (
    CONFIRMED_2BAR_BREAKOUT,
    CONTINUATION_OUTSIDE_KC,
    INSTANT_BURST_BREAKOUT,
    INSTANT_BREAKOUT_INSIDE,
    INSTANT_BREAKOUT_OUTSIDE,
    BREAK_STRONG,
    BREAK_CONFIRM,
    BREAK_CONFIRM_OPP,
    BREAK_STRONG_ADD,
    PURE_MATH_ENTRY_CONFIRMATIONS,
)
from core.gates.meme_coin_gate import MEME_ENTRY_CODES
from core.services.entry_contract import (
    ENTRY_CODES, ENTRY_EVIDENCE_KEYS, KC_PENDING_CODES,
    entry_consolidation_problem,
    ma5_ma15_kc_midline_entry_problem,
    evaluate_entry_contract,
)
from core.services.wait_entry_authority import WaitEntryAuthority

logger = logging.getLogger("uvicorn.error")

MA_PARALLEL_GAP_ATR = 0.10
MA_PARALLEL_GAP_PRICE_PCT = 0.0005
MA_PARALLEL_FLAT_SLOPE_ATR = 0.10
MA_PARALLEL_RELEASE_BODY_ATR = 0.50
MA_PARALLEL_RELEASE_VOLUME_MULTIPLIER = 1.20
MA_PARALLEL_RELEASE_VOLUME_BARS = 3

# 龙虾/USDT 開多最高防火牆參數（防半山腰接刀、防黏合刷單、防追高、防重複開倉）
LOBSTER_LONG_MIN_MA_GAP_ATR = 0.08
LOBSTER_LONG_MIN_MA_GAP_PCT = 0.0005
LOBSTER_LONG_MA_TANGLE_LOOKBACK = 6
LOBSTER_LONG_MA_TANGLE_MAX_CROSSES = 2
LOBSTER_LONG_MA_KC_OVERLAP_ATR = 0.12
LOBSTER_LONG_KC_FLAT_SLOPE_ATR = 0.03
LOBSTER_LONG_1M_KC_STEEP_DOWN_ATR = 0.08
LOBSTER_LONG_MAX_UPPER_WICK_BODY_RATIO = 1.5
LOBSTER_LONG_SPIKE_BODY_ATR = 2.0
LOBSTER_LONG_SPIKE_UPPER_EXT_ATR = 0.35
LOBSTER_LONG_SPIKE_MID_EXT_ATR = 1.8
LOBSTER_LONG_MIN_KC_UPPER_FEE_MULT = 1.8
LOBSTER_LONG_SAME_SIDE_COOLDOWN_BARS = 2
LOBSTER_LONG_PATH_B_NEAR_MID_ATR = 0.35


def _canonical_symbol_matches(left: str, right: str) -> bool:
    from core.symbol_aliases import to_canonical_display_symbol

    try:
        return to_canonical_display_symbol(str(left)) == to_canonical_display_symbol(str(right))
    except Exception:
        return str(left).upper() == str(right).upper()


def _has_active_position_for_symbol(account, symbol, state_machine=None) -> bool:
    if state_machine is not None:
        pos = getattr(state_machine, "current_position", None)
        if pos is not None and getattr(pos, "is_active", False):
            return True
        status = str(getattr(getattr(state_machine, "status", None), "value", getattr(state_machine, "status", None)) or "").upper()
        if status in {"OPEN", "CLOSING"}:
            return True
    if account is None:
        return False
    positions = getattr(account, "positions", None)
    if isinstance(positions, dict):
        for key, pos in positions.items():
            if not isinstance(pos, dict):
                continue
            pos_sym = str(pos.get("symbol") or key)
            if not _canonical_symbol_matches(pos_sym, symbol):
                continue
            try:
                qty = abs(float(pos.get("qty", pos.get("amount", 0.0)) or 0.0))
            except (TypeError, ValueError, OverflowError):
                qty = 1.0
            if qty > 0:
                return True
    closing_lock = getattr(account, "closing_lock", None)
    if isinstance(closing_lock, (set, list, tuple, dict)):
        if any(_canonical_symbol_matches(item, symbol) for item in closing_lock):
            return True
    return False


def _has_open_orders_for_symbol(
    account,
    symbol,
    *,
    wait_authority=None,
    except_trigger_id=None,
    open_orders_count=None,
) -> bool:
    if open_orders_count is not None:
        try:
            if int(open_orders_count) > 0:
                return True
        except (TypeError, ValueError, OverflowError):
            return True
    if account is not None:
        for attr in ("pending_limit_orders", "open_orders", "pending_orders", "active_orders"):
            container = getattr(account, attr, None)
            if container is None:
                continue
            if isinstance(container, (int, float)) and not isinstance(container, bool):
                if container > 0:
                    return True
            elif isinstance(container, dict):
                for key, val in container.items():
                    sym_cand = val.get("symbol") if isinstance(val, dict) and val.get("symbol") else key
                    if _canonical_symbol_matches(sym_cand, symbol):
                        if isinstance(val, (list, tuple, set)):
                            if len(val) > 0:
                                return True
                        elif val is not None:
                            return True
            elif isinstance(container, (list, tuple, set)):
                for item in container:
                    if isinstance(item, dict):
                        item_sym = item.get("symbol") or ""
                        if not item_sym or _canonical_symbol_matches(item_sym, symbol):
                            return True
                    elif _canonical_symbol_matches(item, symbol):
                        return True
        count_attr = getattr(account, "open_orders_count", None)
        if callable(count_attr):
            try:
                if int(count_attr(symbol)) > 0:
                    return True
            except Exception:
                return True
        elif isinstance(count_attr, (int, float)) and not isinstance(count_attr, bool):
            if count_attr > 0:
                return True
    authority = wait_authority or (getattr(account, "wait_entry_authority", None) if account is not None else None)
    if authority is not None and hasattr(authority, "has_inflight_for_symbol"):
        try:
            if authority.has_inflight_for_symbol(symbol, except_trigger_id=except_trigger_id):
                return True
        except Exception:
            return True
    return False


def _extract_1m_ma_fast_slow(closed_1m):
    """Extract consistent 1M fast (MA5) and slow (MA15) series from closed 1m candles."""
    import pandas as pd

    if {"ma5", "ma15"}.issubset(closed_1m.columns):
        fast = pd.to_numeric(closed_1m["ma5"], errors="coerce")
        slow = pd.to_numeric(closed_1m["ma15"], errors="coerce")
        if (
            len(fast) >= 2
            and math.isfinite(float(fast.iloc[-1])) and float(fast.iloc[-1]) > 0
            and math.isfinite(float(slow.iloc[-1])) and float(slow.iloc[-1]) > 0
        ):
            return fast, slow
    if len(closed_1m) < 15 or "close" not in closed_1m.columns:
        return None, None
    closes = pd.to_numeric(closed_1m["close"], errors="coerce")
    fast = closes.rolling(5, min_periods=5).mean()
    slow = closes.rolling(15, min_periods=15).mean()
    if (
        fast.empty or slow.empty
        or not math.isfinite(float(fast.iloc[-1])) or float(fast.iloc[-1]) <= 0
        or not math.isfinite(float(slow.iloc[-1])) or float(slow.iloc[-1]) <= 0
    ):
        return None, None
    return fast, slow


def evaluate_lobster_long_market_rules(
    frame_1m,
    quote,
    *,
    frame_3m=None,
) -> tuple[bool, str | None, dict]:
    """Enforce Lobster LONG market structure rules (Rules 2 & 4) with zero bypass."""
    from core.config import TAKER_FEE_RATE
    from core.services.candle_data import closed_entry_candles
    from core.services.lobster_5m_policy import (
        _kc_midline_direction,
        _resolve_closed_3m_frame,
    )

    if frame_1m is None or not hasattr(frame_1m, "empty") or frame_1m.empty:
        return False, "BLOCKED_LOBSTER_LONG_FIREWALL_DATA_INVALID", {"reason": "EMPTY_1M_FRAME"}
    closed_1m = closed_entry_candles(frame_1m)
    required = {"open", "high", "low", "close", "kc_middle", "kc_upper", "kc_lower", "atr"}
    if len(closed_1m) < 2 or not required.issubset(closed_1m.columns):
        return False, "BLOCKED_LOBSTER_LONG_FIREWALL_DATA_INVALID", {"reason": "INSUFFICIENT_1M_COLUMNS"}

    try:
        curr = closed_1m.iloc[-1]
        prev = closed_1m.iloc[-2]
        c_open = float(curr["open"])
        c_high = float(curr["high"])
        c_low = float(curr["low"])
        c_close = float(curr["close"])
        c_mid = float(curr["kc_middle"])
        c_upper = float(curr["kc_upper"])
        c_lower = float(curr["kc_lower"])
        c_atr = float(curr["atr"])
        p_mid = float(prev["kc_middle"])
        quote_val = float(quote) if quote is not None else c_close
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return False, "BLOCKED_LOBSTER_LONG_FIREWALL_DATA_INVALID", {"reason": "INVALID_1M_NUMERIC"}

    nums = (c_open, c_high, c_low, c_close, c_mid, c_upper, c_lower, c_atr, p_mid, quote_val)
    if (
        not all(math.isfinite(v) and v > 0 for v in nums)
        or not (c_lower < c_mid < c_upper)
        or c_high < max(c_open, c_close)
        or c_low > min(c_open, c_close)
    ):
        return False, "BLOCKED_LOBSTER_LONG_FIREWALL_DATA_INVALID", {"reason": "INVALID_OHLC_OR_KC"}

    details: dict = {
        "prev_1m_open": c_open,
        "prev_1m_high": c_high,
        "prev_1m_low": c_low,
        "prev_1m_close": c_close,
        "kc_middle_1m": c_mid,
        "prev_kc_middle_1m": p_mid,
        "kc_upper_1m": c_upper,
        "atr_1m": c_atr,
        "quote": quote_val,
    }

    # --- Rule 4a: 止跌陽線確認（前一根已收線 1M 必須為陽線 Close > Open，且最新價不低於實體 50%）---
    if c_close <= c_open:
        return False, "BLOCKED_LOBSTER_LONG_PREV_1M_NOT_BULLISH", details
    body = c_close - c_open
    body_50 = c_open + 0.5 * body
    details["bull_body_50"] = body_50
    if quote_val < body_50:
        return False, "BLOCKED_LOBSTER_LONG_PRICE_BELOW_BULL_BODY_50PCT", details

    # --- Rule 4b: 防追高限制（非異常爆拉針 + 上影線 <= 實體 1.5 倍）---
    kc_half = c_upper - c_mid
    upper_wick = max(0.0, c_high - c_close)
    details["upper_wick_ratio"] = round(upper_wick / body, 4) if body > 0 else 999.0
    if upper_wick > LOBSTER_LONG_MAX_UPPER_WICK_BODY_RATIO * body:
        return False, "BLOCKED_LOBSTER_LONG_UPPER_WICK_TOO_LONG", details

    is_spike = (
        c_close > c_upper + LOBSTER_LONG_SPIKE_UPPER_EXT_ATR * c_atr
        or quote_val > c_upper + LOBSTER_LONG_SPIKE_UPPER_EXT_ATR * c_atr
        or (c_close - c_mid) > max(1.15 * kc_half, LOBSTER_LONG_SPIKE_MID_EXT_ATR * c_atr)
        or body > LOBSTER_LONG_SPIKE_BODY_ATR * c_atr
    )
    if is_spike:
        return False, "BLOCKED_LOBSTER_LONG_ANTI_CHASE_SPIKE", details

    # --- Rule 4c: 通道空間濾網（雙重價格基準：已收線收盤價與即時市價距 1M KC 上軌皆須 > 雙邊手續費 × 1.8，原始價格百分比不乘槓桿）---
    round_trip_fee_dist = 2.0 * max(0.0, float(TAKER_FEE_RATE)) * quote_val
    min_room = LOBSTER_LONG_MIN_KC_UPPER_FEE_MULT * round_trip_fee_dist
    room_quote = c_upper - quote_val
    room_close = c_upper - c_close
    details["room_to_upper"] = min(room_quote, room_close)
    details["min_room_fee_1_8x"] = min_room
    if room_quote <= min_room or room_close <= min_room:
        return False, "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_1_8X", details

    # --- Rule 2a: 1M 均線多頭開口與防黏合／糾纏／中軌重疊走平 ---
    ma_fast_series, ma_slow_series = _extract_1m_ma_fast_slow(closed_1m)
    if ma_fast_series is None or ma_slow_series is None:
        return False, "BLOCKED_LOBSTER_LONG_FIREWALL_DATA_INVALID", {
            **details, "reason": "MA_FAST_SLOW_UNAVAILABLE",
        }
    ma_fast = float(ma_fast_series.iloc[-1])
    ma_slow = float(ma_slow_series.iloc[-1])
    ma_gap = ma_fast - ma_slow
    min_ma_gap = max(
        LOBSTER_LONG_MIN_MA_GAP_ATR * c_atr,
        LOBSTER_LONG_MIN_MA_GAP_PCT * quote_val,
    )
    details.update({
        "ma_fast_1m": ma_fast,
        "ma_slow_1m": ma_slow,
        "ma_gap": ma_gap,
        "min_ma_gap": min_ma_gap,
    })
    if ma_fast <= ma_slow:
        return False, "BLOCKED_LOBSTER_LONG_MA_NOT_BULLISH", details
    if ma_gap < min_ma_gap:
        return False, "BLOCKED_LOBSTER_LONG_MA_ADHESION_CHOP", details

    # 均線糾纏檢查（近 6 根已收線 1M 頻繁交錯且未拉開明顯大開口）
    lookback = min(LOBSTER_LONG_MA_TANGLE_LOOKBACK, len(closed_1m))
    diff_window = (ma_fast_series.iloc[-lookback:] - ma_slow_series.iloc[-lookback:]).dropna().to_numpy(dtype=float)
    if len(diff_window) >= 3:
        signs = np.sign(diff_window)
        nonzero_signs = signs[signs != 0]
        cross_count = int(np.count_nonzero(nonzero_signs[1:] != nonzero_signs[:-1])) if len(nonzero_signs) >= 2 else 0
        details["ma_cross_count_6"] = cross_count
        clear_breakaway_gap = max(0.18 * c_atr, 0.001 * quote_val)
        if cross_count >= LOBSTER_LONG_MA_TANGLE_MAX_CROSSES and ma_gap < clear_breakaway_gap:
            return False, "BLOCKED_LOBSTER_LONG_MA_TANGLE_CHOP", details

    # 禁止均線與 1M KC 中軌重疊走平時開單
    delta_1m = c_mid - p_mid
    ma_overlaps_mid = (
        abs(ma_fast - c_mid) <= LOBSTER_LONG_MA_KC_OVERLAP_ATR * c_atr
        and abs(ma_slow - c_mid) <= LOBSTER_LONG_MA_KC_OVERLAP_ATR * c_atr
    )
    mid_is_flat = abs(delta_1m) <= LOBSTER_LONG_KC_FLAT_SLOPE_ATR * c_atr
    if ma_overlaps_mid and mid_is_flat:
        return False, "BLOCKED_LOBSTER_LONG_MA_KC_OVERLAP_FLAT", details

    # --- Rule 2b: 1M KC 中軌斜率向上；剛拐頭未明顯向上時，須 3M 中軌明確向上 + 價格穩站 3M 中軌上 + 1M 未持續陡峭下彎 ---
    if delta_1m > 0:
        details["kc_slope_mode"] = "1M_KC_MIDLINE_UP"
        return True, None, details

    prev2_mid = None
    if len(closed_1m) >= 3:
        try:
            val_prev2 = float(closed_1m.iloc[-3]["kc_middle"])
            if math.isfinite(val_prev2) and val_prev2 > 0:
                prev2_mid = val_prev2
        except (KeyError, TypeError, ValueError, OverflowError):
            prev2_mid = None

    steep_single_down = delta_1m < -LOBSTER_LONG_1M_KC_STEEP_DOWN_ATR * c_atr
    steep_consecutive_down = (
        prev2_mid is not None
        and c_mid < p_mid < prev2_mid
        and (prev2_mid - c_mid) >= 0.10 * c_atr
    )
    if steep_single_down or steep_consecutive_down:
        return False, "BLOCKED_LOBSTER_LONG_1M_KC_STEEP_DOWN", details

    closed_3m = _resolve_closed_3m_frame(frame_1m, frame_3m)
    if closed_3m is not None and len(closed_3m) >= 2:
        dir_3m, _, curr_mid_3m, _ = _kc_midline_direction(
            closed_3m, expected_interval_ms=180_000,
        )
        details["dir_3m"] = dir_3m
        details["kc_middle_3m"] = curr_mid_3m
        if (
            dir_3m == "UP"
            and math.isfinite(curr_mid_3m) and curr_mid_3m > 0
            and c_close > curr_mid_3m
            and quote_val > curr_mid_3m
        ):
            details["kc_slope_mode"] = "3M_KC_FLOOR_PULLBACK_STOP_DROP"
            return True, None, details

    return False, "BLOCKED_LOBSTER_LONG_1M_KC_MIDLINE_NOT_UP", details


def evaluate_lobster_long_entry_firewall(
    account,
    symbol: str,
    frame_1m,
    quote,
    *,
    frame_3m=None,
    state_machine=None,
    wait_authority=None,
    except_trigger_id=None,
    open_orders_count=None,
    now_ms=None,
    current_bar_open_ms=None,
) -> tuple[bool, str | None, dict]:
    """Highest non-bypassable firewall for all 龙虾/USDT LONG entries (Rules 1-5)."""
    from core.services.candle_data import closed_entry_candles
    from core.services.post_exit_reentry_guard import (
        lobster_long_post_exit_guard_problem,
        same_1m_bar_entry_lock_problem,
    )

    # Rule 5a: 防重複開倉鎖（無持倉 + 無未成交委託單 open_orders == 0 + 同根 1M 最多一次開倉）
    if _has_active_position_for_symbol(account, symbol, state_machine=state_machine):
        return False, "BLOCKED_LOBSTER_LONG_POSITION_ALREADY_OPEN", {}
    if _has_open_orders_for_symbol(
        account,
        symbol,
        wait_authority=wait_authority,
        except_trigger_id=except_trigger_id,
        open_orders_count=open_orders_count,
    ):
        return False, "BLOCKED_LOBSTER_LONG_OPEN_ORDERS_PRESENT", {}
    same_1m_dup = same_1m_bar_entry_lock_problem(
        account,
        symbol,
        frame_1m,
        state_machine=state_machine,
        now_ms=now_ms,
        current_bar_open_ms=current_bar_open_ms,
    )
    if same_1m_dup:
        return False, same_1m_dup, {}

    # Rule 5d: 數據恢復保護（從 WAIT_DATA_SUSPENDED 恢復後須等待至少 1 根完整 1M K 線收線）
    latest_closed_bar_id = None
    if frame_1m is not None and hasattr(frame_1m, "empty") and not frame_1m.empty:
        closed_for_recovery = closed_entry_candles(frame_1m)
        if not closed_for_recovery.empty and "timestamp" in closed_for_recovery.columns:
            try:
                ts_val = float(closed_for_recovery.iloc[-1]["timestamp"])
                if math.isfinite(ts_val) and ts_val > 0:
                    latest_closed_bar_id = int(ts_val * 1000.0 if ts_val < 1e11 else ts_val)
            except (TypeError, ValueError, OverflowError):
                latest_closed_bar_id = None
    authority = wait_authority or (
        getattr(account, "wait_entry_authority", None) if account is not None else None
    )
    if authority is not None and hasattr(authority, "data_recovery_lock_problem"):
        recovery_problem = authority.data_recovery_lock_problem(
            symbol, latest_closed_bar_id=latest_closed_bar_id,
        )
        if recovery_problem:
            return False, recovery_problem, {
                "latest_closed_bar_id": latest_closed_bar_id,
            }

    # Rule 3 & Rule 5b/5c: 平多後防接刀雙路徑（路徑 A / 路徑 B）、2 根同向冷卻、平空反手豁免
    post_exit_problem, post_exit_details = lobster_long_post_exit_guard_problem(
        account,
        symbol,
        frame_1m,
        quote,
        state_machine=state_machine,
        now_ms=now_ms,
        current_bar_open_ms=current_bar_open_ms,
        cooldown_bars=LOBSTER_LONG_SAME_SIDE_COOLDOWN_BARS,
        path_b_near_mid_atr=LOBSTER_LONG_PATH_B_NEAR_MID_ATR,
    )
    if post_exit_problem:
        return False, post_exit_problem, post_exit_details

    # Rule 2 & Rule 4: 止跌陽線確認、實體 50%、防爆拉追高、上影線<=1.5x、通道空間>2.5x手續費、均線多頭開口/防黏合、1M/3M中軌斜率
    market_ok, market_problem, market_details = evaluate_lobster_long_market_rules(
        frame_1m, quote, frame_3m=frame_3m,
    )
    merged_details = {**post_exit_details, **market_details}
    if not market_ok:
        return False, market_problem, merged_details
    return True, None, merged_details


async def _enforce_lobster_long_firewall_async(
    account,
    symbol: str,
    frame_1m,
    quote,
    *,
    frame_3m=None,
    state_machine=None,
    wait_authority=None,
    except_trigger_id=None,
    now_ms=None,
    current_bar_open_ms=None,
) -> dict:
    """Async wrapper that also checks live exchange open_orders when available."""
    open_orders_count = None
    if (
        account is not None
        and hasattr(account, "last_sync_at")
        and getattr(account, "exchange", None) is not None
        and callable(getattr(account.exchange, "fetch_open_orders", None))
    ):
        try:
            from core.symbol_aliases import to_binance_usdm_symbol

            exchange_orders = await account.exchange.fetch_open_orders(
                to_binance_usdm_symbol(symbol)
            )
            open_orders_count = len(exchange_orders or [])
        except Exception as exc:
            raise ValueError(
                "[FORBIDDEN_ENTRY] BLOCKED_LOBSTER_LONG_OPEN_ORDERS_PRESENT"
            ) from exc
    if state_machine is None and account is not None:
        sm_map = getattr(account, "_step4_state_machines", None)
        if isinstance(sm_map, dict):
            state_machine = sm_map.get(symbol)
            if state_machine is None:
                for sm_key, sm_val in sm_map.items():
                    if _canonical_symbol_matches(sm_key, symbol):
                        state_machine = sm_val
                        break
    allowed, block_reason, details = evaluate_lobster_long_entry_firewall(
        account,
        symbol,
        frame_1m,
        quote,
        frame_3m=frame_3m,
        state_machine=state_machine,
        wait_authority=wait_authority,
        except_trigger_id=except_trigger_id,
        open_orders_count=open_orders_count,
        now_ms=now_ms,
        current_bar_open_ms=current_bar_open_ms,
    )
    if not allowed:
        logger.warning(
            "LOBSTER_LONG_ENTRY_FIREWALL_VETO symbol=%s reason=%s details=%s",
            symbol, block_reason, details,
        )
        raise ValueError(f"[FORBIDDEN_ENTRY] {block_reason}")
    return details


class EntryFirewall:
    @classmethod
    def verify_can_open(cls, frame, side, code, symbol=None):
        """Only a supported, freshly validated contract authorizes automatic entry."""
        from core.symbol_aliases import is_auto_entry_symbol
        if not is_auto_entry_symbol(symbol):
            raise ValueError(
                "[FORBIDDEN_ENTRY] AUTOMATIC_ENTRY_SYMBOL_DISABLED: "
                + str(symbol)
            )
        from core.symbol_aliases import is_chop_filter_symbol
        if is_chop_filter_symbol(symbol):
            consolidation_problem = entry_consolidation_problem(
                frame, None, side=side,
            )
            if consolidation_problem:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] " + consolidation_problem
                )
        require_final_trend_alignment(
            frame,
            side,
            symbol,
            entry_confirmation=(
                "CONFIRMED_2BAR_BREAKOUT" if code in KC_PENDING_CODES else None
            ),
        )
        if code not in ENTRY_CODES:
            raise ValueError('[FORBIDDEN_ENTRY] 已停用的自動入口訊號')
        decision = evaluate_entry_contract(frame, code=code, symbol=symbol)
        if decision is None or decision['side'] != side:
            raise ValueError('[FORBIDDEN_ENTRY] 最新行情不符合入口訊號')
        return decision


def validate_entry_frame(frame, side, code, symbol=None):
    return EntryFirewall.verify_can_open(frame, side, code, symbol=symbol)


def ma_parallel_chop_problem(frame, side, quote=None):
    """Lock automatic entries on compressed/flat MAs until directional expansion."""
    from core.services.candle_data import closed_entry_candles

    side = str(side or "").upper()
    if side not in ("LONG", "SHORT"):
        return "BLOCKED_MA_PARALLEL_SIDE_INVALID"
    try:
        closed = closed_entry_candles(frame)
        if len(closed) < 2 or not {
            "ma5", "ma15", "atr", "close", "open",
        }.issubset(closed.columns):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        previous, current = closed.iloc[-2], closed.iloc[-1]
        live = frame.iloc[-1]
        live_is_closed = live.get("is_closed", False)
        has_live = not (
            live_is_closed is True
            or (type(live_is_closed).__name__ == "bool_" and bool(live_is_closed))
        )
        quote_value = float(
            quote if quote is not None
            else live.get("close") if has_live
            else current.get("close")
        )
        current_close = float(current["close"])
        current_ma5 = float(current["ma5"])
        current_ma15 = float(current["ma15"])
        current_atr = float(current["atr"])
        previous_ma5 = float(previous["ma5"])
        previous_ma15 = float(previous["ma15"])
        previous_atr = float(previous["atr"])
        previous_close = float(previous["close"])
        values = (
            quote_value, current_close, current_ma5, current_ma15,
            current_atr, previous_ma5, previous_ma15, previous_atr,
            previous_close,
        )
        if (
            not all(math.isfinite(value) and value > 0 for value in values)
            or current_atr <= 0
            or previous_atr <= 0
        ):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        if has_live:
            live_close = float(live.get("close"))
            live_open = float(live.get("open"))
            if not all(
                math.isfinite(value) and value > 0
                for value in (live_close, live_open)
            ):
                return "BLOCKED_MA_PARALLEL_DATA_INVALID"
            current_ma5 += (quote_value - current_close) / 5.0
            current_ma15 += (quote_value - current_close) / 15.0
            entry_open = live_open
            entry_close = quote_value
            release_volume = live.get("volume")
            release_volume_history = closed["volume"].tail(
                MA_PARALLEL_RELEASE_VOLUME_BARS,
            ) if "volume" in closed else ()
            atr = current_atr
        else:
            entry_open = float(current["open"])
            entry_close = quote_value
            release_volume = current.get("volume")
            release_volume_history = closed["volume"].iloc[
                -(MA_PARALLEL_RELEASE_VOLUME_BARS + 1):-1
            ] if "volume" in closed else ()
            atr = current_atr

        if not all(
            math.isfinite(value) and value > 0
            for value in (current_ma5, current_ma15, entry_open, entry_close)
        ):
            return "BLOCKED_MA_PARALLEL_DATA_INVALID"

        gap = abs(current_ma5 - current_ma15)
        previous_gap = abs(previous_ma5 - previous_ma15)
        gap_threshold = max(
            MA_PARALLEL_GAP_ATR * atr,
            MA_PARALLEL_GAP_PRICE_PCT * quote_value,
        )
        ma5_slope = current_ma5 - previous_ma5
        ma15_slope = current_ma15 - previous_ma15

        def locked_status():
            logger.info(
                "MA_PARALLEL_GATE status=CHOP / PARALLEL_LOCKED side=%s "
                "gap_atr=%.4f gap_pct=%.4f ma5_slope_atr=%.4f "
                "ma15_slope_atr=%.4f",
                side,
                gap / atr,
                gap / quote_value,
                ma5_slope / atr,
                ma15_slope / atr,
            )
            return "BLOCKED_MA_PARALLEL_CHOP"

        def compressed(row_gap, row_threshold, slope5, slope15, row_atr):
            return (
                row_gap < row_threshold
                or (
                    abs(slope5) < MA_PARALLEL_FLAT_SLOPE_ATR * row_atr
                    and abs(slope15) < MA_PARALLEL_FLAT_SLOPE_ATR * row_atr
                )
            )

        def directional_release(
            row_open, row_close, row_atr, row_gap, prior_gap,
            slope5, row_volume, volume_history,
        ):
            try:
                volume_values = [float(value) for value in volume_history]
                row_volume = float(row_volume)
            except (TypeError, ValueError, OverflowError):
                return False
            if (
                len(volume_values) != MA_PARALLEL_RELEASE_VOLUME_BARS
                or not all(math.isfinite(value) and value > 0 for value in volume_values)
                or not math.isfinite(row_volume)
                or row_volume <= 0
            ):
                return False
            volume_average = sum(volume_values) / len(volume_values)
            directional_body = (
                row_close - row_open
                if side == "LONG"
                else row_open - row_close
            )
            ma5_aligned = slope5 > 0 if side == "LONG" else slope5 < 0
            return (
                row_gap > prior_gap
                and ma5_aligned
                and directional_body >= MA_PARALLEL_RELEASE_BODY_ATR * row_atr
                and row_volume
                >= MA_PARALLEL_RELEASE_VOLUME_MULTIPLIER * volume_average
            )

        locked = False
        history_stop = len(closed) if has_live else len(closed) - 1
        for index in range(1, history_stop):
            row = closed.iloc[index]
            row_ma5 = float(row["ma5"])
            row_ma15 = float(row["ma15"])
            row_atr = float(row["atr"])
            row_close = float(row["close"])
            row_gap = abs(row_ma5 - row_ma15)
            row_threshold = max(
                MA_PARALLEL_GAP_ATR * row_atr,
                MA_PARALLEL_GAP_PRICE_PCT * row_close,
            )
            prior_gap = row_gap
            slope5 = slope15 = 0.0
            if index:
                prior = closed.iloc[index - 1]
                prior_ma5 = float(prior["ma5"])
                prior_ma15 = float(prior["ma15"])
                prior_gap = abs(prior_ma5 - prior_ma15)
                slope5 = row_ma5 - prior_ma5
                slope15 = row_ma15 - prior_ma15
            row_locked = compressed(
                row_gap, row_threshold, slope5, slope15, row_atr,
            )
            if row_locked:
                locked = True
            elif locked and index >= MA_PARALLEL_RELEASE_VOLUME_BARS:
                volume_history = (
                    closed["volume"].iloc[
                        index - MA_PARALLEL_RELEASE_VOLUME_BARS:index
                    ] if "volume" in closed else ()
                )
                if directional_release(
                    float(row["open"]), row_close, row_atr, row_gap,
                    prior_gap, slope5, row.get("volume"), volume_history,
                ):
                    locked = False

        if compressed(gap, gap_threshold, ma5_slope, ma15_slope, atr):
            locked = True
        elif locked and directional_release(
            entry_open, entry_close, atr, gap, previous_gap,
            ma5_slope, release_volume, release_volume_history,
        ):
            locked = False
        if locked:
            return locked_status()

        return None
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return "BLOCKED_MA_PARALLEL_DATA_INVALID"


def _is_pv_entry_verified(frame, side, *, quote=None, symbol=None):
    """複驗峰谷轉向或條件反手授權（共用 helpers，避免重複判斷與漏傳 symbol）。"""
    attrs = getattr(frame, "attrs", None)
    if not isinstance(attrs, dict) or not (attrs.get("is_peak_valley_inflection") or attrs.get("is_pv_flip")):
        return False, False
    from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry

    pv_eval = evaluate_peak_valley_inflection_entry(
        frame, live_price=quote, symbol=symbol, require_directional_candle=True,
    )
    pv_verified = (
        pv_eval.get("action") == f"OPEN_{side}"
        and not pv_eval.get("is_consolidation")
    )
    pv_flip_verified = False
    if not pv_verified and attrs.get("is_pv_flip"):
        from core.services.low_latency_exit import verify_pv_flip_entry_authority

        fallback_price = quote
        if fallback_price is None and hasattr(frame, "iloc") and len(frame) > 0:
            fallback_price = frame.iloc[-1].get("close")
        pv_flip_verified = verify_pv_flip_entry_authority(
            frame,
            side=side,
            live_price=float(fallback_price or 0.0),
            context=attrs,
            symbol=symbol,
        )
        if pv_flip_verified:
            pv_verified = True
    return pv_verified, pv_flip_verified


def ma5_ma15_entry_gate_problem(
    frame, side, quote=None, *, entry_confirmation=None,
    is_continuation_entry=False, is_instant_breakout=False,
    is_manual=False, symbol=None,
):
    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    is_relaxed_ma = str(entry_confirmation or "").upper() in {
        "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER",
        "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
        "MEME_PEAK_HUNTER", "BREAKOUT", "CONTINUATION",
    }
    is_confirmed_outer_entry = is_relaxed_ma or has_valid_wild_outer_confirmation(
        frame, normalized_side, entry_confirmation, quote=quote, symbol=symbol,
    )
    structure_problem = market_structure_gate_problem(
        frame,
        normalized_side,
        quote=quote,
        enforce_ma_direction=not is_manual and not is_instant_breakout and not is_relaxed_ma,
        is_confirmed_outer_entry=is_confirmed_outer_entry,
        is_continuation_entry=(
            is_continuation_entry
            or str(entry_confirmation or "").upper() in {
                "CONTINUATION_OUTSIDE_KC", "CONFIRMED_2BAR_CONTINUATION",
                "CONTINUATION", "KC_CONTINUATION_ENTRY",
                "TRIGGER_C_CONTINUATION", "POST_CLOSE_CONTINUATION_ENTRY",
            }
        ),
        is_instant_breakout=is_instant_breakout,
        is_manual=is_manual,
        symbol=symbol,
        is_relaxed_ma_entry=is_relaxed_ma,
    )
    if structure_problem:
        return structure_problem
    pv_verified, _ = _is_pv_entry_verified(
        frame, normalized_side, quote=quote, symbol=symbol,
    )
    if is_confirmed_outer_entry or is_manual or pv_verified:
        return None
    return ma_parallel_chop_problem(frame, normalized_side, quote=quote)


def has_valid_wild_outer_confirmation(frame, side, confirmation, quote=None, *, symbol=None):
    from core.gates.breakout_continuation_entry_gate import (
        BreakoutContinuationEntryGate,
    )
    from core.services.candle_data import closed_entry_candles

    try:
        closed = closed_entry_candles(frame)
        live = None
        tick_price = float(quote or 0.0)
        if frame is not None and not frame.empty:
            last = frame.iloc[-1]
            if not bool(last.get("is_closed", True)):
                live = last.to_dict()
                if tick_price <= 0:
                    tick_price = float(live.get("close") or 0.0)
            elif tick_price > 0:
                # Match trend_riding_strategy: the latest quote is a synthetic
                # in-progress candle after the most recent closed candle.
                live = last.to_dict()
                live["close"] = tick_price
                live["high"] = max(float(live.get("high", tick_price)), tick_price)
                live["low"] = min(float(live.get("low", tick_price)), tick_price)
                live["is_closed"] = False
                tf_ms = float(frame.attrs.get("timeframe_ms", 60000.0) or 60000.0)
                live["timestamp"] = float(live.get("timestamp", 0.0)) + tf_ms
        if tick_price <= 0:
            tick_price = None
        return (
            BreakoutContinuationEntryGate.validate_closed_outer_entry(
                closed.to_dict("records"), side, confirmation,
                tick_price=tick_price,
                live_candle=live,
                symbol=symbol,
            )
            is not None
        )
    except (
        AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError,
    ):
        return False


def market_structure_gate_problem(
    frame, side, quote=None, *, enforce_ma_direction=True,
    is_confirmed_outer_entry=False, is_continuation_entry=False,
    is_instant_breakout=False, is_manual=False, symbol=None,
    is_relaxed_ma_entry=False,
):
    from core.services.candle_data import closed_entry_candles

    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    diagnostics = {
        "slopes": "unavailable",
        "gap": "unavailable",
        "min_gap": "unavailable",
        "atr": "unavailable",
        "price": "unavailable",
    }

    def veto(reason):
        logger.warning(
            "MARKET_STRUCTURE_GATE status=VETO reason=%s side=%s "
            "slopes=%s ma_gap=%s min_gap=%s atr=%s price=%s",
            reason,
            normalized_side,
            diagnostics["slopes"],
            diagnostics["gap"],
            diagnostics["min_gap"],
            diagnostics["atr"],
            diagnostics["price"],
        )
        return reason

    try:
        closed = closed_entry_candles(frame)
        required = {
            "close", "ma5", "ma15", "kc_upper", "kc_middle", "kc_lower", "atr",
        }
        minimum_bars = 3 if is_confirmed_outer_entry else 15
        if len(closed) < minimum_bars:
            return veto("BLOCKED_INSUFFICIENT_DATA")
        if not required.issubset(closed.columns):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")

        recent = closed.tail(15)
        values = {
            name: recent[name].to_numpy(dtype=float)
            for name in required
        }
        if any(not np.isfinite(series).all() or (series <= 0).any()
               for series in values.values()):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        current_atr = float(values["atr"][-1])
        current_price = float(
            quote if quote is not None else values["close"][-1]
        )
        diagnostics.update(atr=f"{current_atr:.8f}", price=f"{current_price:.8f}")
        if not math.isfinite(current_price) or current_price <= 0:
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        if not (
            values["kc_lower"][-1] < values["kc_middle"][-1]
            < values["kc_upper"][-1]
        ):
            return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")
        alignment_problem = ma5_ma15_kc_midline_entry_problem(
            normalized_side,
            values["ma5"][-1],
            values["ma15"][-1],
            values["kc_middle"][-1],
            current_atr,
            values["kc_middle"][-2],
        )
        if alignment_problem:
            return veto(alignment_problem)

        def normalized_slope(series):
            window = series[-3:]
            x = np.arange(3, dtype=float)
            slope = float(np.polyfit(x, window, 1)[0])
            return slope / current_price

        slopes = {
            "MA5": normalized_slope(values["ma5"]),
            "MA15": normalized_slope(values["ma15"]),
            "KC_UPPER": normalized_slope(values["kc_upper"]),
            "KC_MIDDLE": normalized_slope(values["kc_middle"]),
            "KC_LOWER": normalized_slope(values["kc_lower"]),
        }
        gap = abs(float(values["ma5"][-1] - values["ma15"][-1]))
        relaxed_continuation = bool(is_continuation_entry)
        from core.symbol_aliases import is_meme_breakout_symbol
        is_meme = is_meme_breakout_symbol(symbol)
        gap_atr = (
            (0.03 if relaxed_continuation else 0.04)
            if is_meme
            else (0.10 if relaxed_continuation else 0.15)
        )
        gap_price_pct = 0.0001 if is_meme else MA_PARALLEL_GAP_PRICE_PCT
        min_mult = 0.5 if is_relaxed_ma_entry else 1.0
        min_gap = (
            max(gap_atr * current_atr, gap_price_pct * current_price)
            if current_atr > 0
            else gap_price_pct * current_price
        ) * min_mult
        diagnostics.update(
            slopes=",".join(f"{key}:{value:.8f}" for key, value in slopes.items()),
            gap=f"{gap:.8f}",
            min_gap=f"{min_gap:.8f}",
        )

        pv_verified, pv_flip_verified = _is_pv_entry_verified(
            frame,
            normalized_side,
            quote=float(quote or current_price),
            symbol=symbol,
        )

        if not is_manual and not pv_verified and not is_confirmed_outer_entry and not is_relaxed_ma_entry and enforce_ma_direction:
            # 破軌加速與中軌放行：若價格已破下軌且在 MA5 之下，或突破上軌且在 MA5 之上，絕不因滯後的 MA15 斜率阻斷！
            is_breakout_action = (
                (normalized_side == "SHORT" and current_price <= values["kc_lower"][-1] and current_price <= values["ma5"][-1])
                or (normalized_side == "LONG" and current_price >= values["kc_upper"][-1] and current_price >= values["ma5"][-1])
            )
            if not is_breakout_action:
                if normalized_side == "LONG" and slopes["MA15"] < 0:
                    return veto("VETO_BLOCKED_LONG_ON_FALLING_MA15")
                if normalized_side == "SHORT" and slopes["MA15"] > 0:
                    return veto("VETO_BLOCKED_SHORT_ON_RISING_MA15")

        if not is_manual and not pv_verified:
            if relaxed_continuation and not is_confirmed_outer_entry:
                continuation_rail = float(
                    values["kc_upper" if normalized_side == "LONG" else "kc_lower"][-1]
                )
                if normalized_side == "LONG" and current_price <= continuation_rail:
                    return veto("VETO_CONTINUATION_NOT_OUTSIDE_KC_UPPER")
                if normalized_side == "SHORT" and current_price >= continuation_rail:
                    return veto("VETO_CONTINUATION_NOT_OUTSIDE_KC_LOWER")
                ma5_slope = slopes["MA5"]
                if normalized_side == "LONG" and ma5_slope <= 0:
                    return veto("VETO_CONTINUATION_MA5_NOT_RISING_LONG")
                if normalized_side == "SHORT" and ma5_slope >= 0:
                    return veto("VETO_CONTINUATION_MA5_NOT_FALLING_SHORT")
            elif is_confirmed_outer_entry or is_relaxed_ma_entry:
                # Outer band breakout and relaxed MA entries allow slow slope expansion
                pass
            else:
                for name, slope in slopes.items():
                    if abs(slope) < 0.00015:
                        return veto(f"VETO_LINE_PARALLEL_OR_FLAT_{name}")

        if not is_manual and not pv_verified and not is_relaxed_ma_entry and gap < min_gap:
            return veto(
                f"VETO_MA_TOO_CLOSE (dist: {gap:.8f} < min: {min_gap:.8f})"
            )

        if not is_confirmed_outer_entry and not is_relaxed_ma_entry and not is_manual and not pv_verified:
            window = 10
            ma_diff = values["ma5"][-window:] - values["ma15"][-window:]
            crosses = np.flatnonzero(np.diff(np.sign(ma_diff)))
            if len(crosses) > 1:
                return veto(
                    f"VETO_FREQUENT_MA_CROSSES (count: {len(crosses)} in {window} bars)"
                )
            if len(crosses):
                bars_since_last_cross = (window - 1) - int(crosses[-1])
                if bars_since_last_cross < 4 and gap < current_atr * 0.25:
                    return veto(
                        "VETO_CHOP_AFTER_CROSS "
                        f"(bars_since_cross: {bars_since_last_cross})"
                    )

        if not is_confirmed_outer_entry and not is_relaxed_ma_entry and not is_manual and not pv_verified:
            ma5_diffs = np.diff(values["ma5"][-12:])
            direction_turns = np.flatnonzero(np.diff(np.sign(ma5_diffs)))
            if len(direction_turns) >= 3:
                return veto(
                    "VETO_REGULAR_WAVE_OSCILLATION "
                    f"(turns: {len(direction_turns)} in 12 bars)"
                )

        ma5_rising = slopes["MA5"] > 0
        ma5_falling = slopes["MA5"] < 0
        ma5 = float(values["ma5"][-1])
        ma15 = float(values["ma15"][-1])
        previous_ma5 = float(values["ma5"][-2])
        if enforce_ma_direction and normalized_side == "LONG":
            long_ma_aligned = (
                (ma5 > ma15 and ma5_rising and ma5 > previous_ma5)
                or (is_relaxed_ma_entry and current_price >= values["kc_middle"][-1] and ma5 >= ma15)
                or (is_continuation_entry and current_price > values["kc_middle"][-1] and current_price >= ma5)
                or (pv_verified and ma5 > previous_ma5)
                or pv_flip_verified
            )
            if not long_ma_aligned:
                return veto("VETO_LONG_MA_CONDITION_NOT_MET")
        if enforce_ma_direction and normalized_side == "SHORT":
            short_ma_aligned = (
                (ma5 < ma15 and ma5_falling and ma5 < previous_ma5)
                or (is_relaxed_ma_entry and current_price <= values["kc_middle"][-1] and ma5 <= ma15)
                or (is_continuation_entry and current_price < values["kc_middle"][-1] and current_price <= ma5)
                or (pv_verified and ma5 < previous_ma5)
                or pv_flip_verified
            )
            if not short_ma_aligned:
                return veto("VETO_SHORT_MA_CONDITION_NOT_MET")
        return None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return veto("BLOCKED_MARKET_STRUCTURE_DATA_INVALID")


def require_ma5_ma15_entry_gates(frame, side, quote=None, *, is_manual=False):
    problem = ma5_ma15_entry_gate_problem(frame, side, quote=quote, is_manual=is_manual)
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def final_trend_alignment_problem(
    frame, side, quote=None, *, entry_confirmation=None,
    symbol=None,
):
    """Fail closed unless completed KC and MA5/MA15 agree with the order side."""
    from core.gates.strict_entry_and_immunity_gate import resolve_kc_trend
    from core.services.candle_data import closed_entry_candles

    normalized_side = str(side or "").upper()
    if normalized_side not in ("LONG", "SHORT"):
        return "BLOCKED_FINAL_ENTRY_SIDE_INVALID"
    try:
        closed = closed_entry_candles(frame)
        if len(closed) < 2:
            return "BLOCKED_FINAL_TREND_DATA_INSUFFICIENT"
        current, previous = closed.iloc[-1], closed.iloc[-2]
        ma5 = float(current["ma5"])
        ma15 = float(current["ma15"])
        kc_middle = float(current["kc_middle"])
        previous_middle = float(previous["kc_middle"])
        values = (ma5, ma15, kc_middle, previous_middle)
        if not all(math.isfinite(value) and value > 0 for value in values):
            return "BLOCKED_FINAL_TREND_DATA_INVALID"

        is_relaxed_ma_entry = entry_confirmation in {
            "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER", "MEME_PEAK_HUNTER",
            "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
            "BREAKOUT", "CONTINUATION",
        }
        is_confirmed_outer_entry = is_relaxed_ma_entry or entry_confirmation in {
            INSTANT_BREAKOUT_INSIDE,
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION_OUTSIDE_KC",
            "INSTANT_BURST_BREAKOUT",
        }
        is_continuation_entry = entry_confirmation in {
            "CONTINUATION_OUTSIDE_KC", "CONFIRMED_2BAR_CONTINUATION",
            "CONTINUATION", "KC_CONTINUATION_ENTRY",
            "TRIGGER_C_CONTINUATION", "POST_CLOSE_CONTINUATION_ENTRY",
        }
        is_live_big_trigger = entry_confirmation == "WAIT_LIVE_BIG_TRIGGER"
        if is_confirmed_outer_entry and not is_relaxed_ma_entry and not has_valid_wild_outer_confirmation(
            frame, normalized_side, entry_confirmation, quote=quote, symbol=symbol,
        ):
            return "BLOCKED_WILD_OUTER_ENTRY_CONFIRMATION_INVALID"
        if is_confirmed_outer_entry or is_relaxed_ma_entry or len(closed) >= 15:
            ma_gate_problem = ma5_ma15_entry_gate_problem(
                frame,
                normalized_side,
                quote=quote,
                entry_confirmation=(
                    entry_confirmation if (is_confirmed_outer_entry or is_relaxed_ma_entry) else None
                ),
                is_continuation_entry=(
                    is_continuation_entry
                    or (
                        is_relaxed_ma_entry
                        and entry_confirmation != "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                    )
                ),
                is_instant_breakout=(
                    entry_confirmation in (INSTANT_BREAKOUT_INSIDE, "INSTANT_BURST_BREAKOUT", "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT")
                ),
                symbol=symbol,
            )
            if ma_gate_problem:
                return ma_gate_problem

        if is_confirmed_outer_entry and not is_relaxed_ma_entry:
            latest_row = frame.iloc[-1]
            try:
                latest_price = float(
                    quote if quote is not None
                    else latest_row.get("close", current["close"])
                )
                latest_upper = float(latest_row["kc_upper"])
                latest_lower = float(latest_row["kc_lower"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return "BLOCKED_WILD_OUTER_QUOTE_INVALID"
            if not all(
                math.isfinite(value) and value > 0
                for value in (latest_price, latest_upper, latest_lower)
            ) or latest_upper <= latest_lower:
                return "BLOCKED_WILD_OUTER_QUOTE_INVALID"
            if (
                normalized_side == "LONG" and latest_price <= latest_upper
            ) or (
                normalized_side == "SHORT" and latest_price >= latest_lower
            ):
                return "BLOCKED_WILD_OUTER_QUOTE_RETURNED_INSIDE_KC"
            return None

        trend = resolve_kc_trend(frame)
        if normalized_side == "LONG":
            previous_ma5 = float(previous["ma5"])
            previous_ma15 = float(previous["ma15"])
            if not all(
                math.isfinite(value) and value > 0
                for value in (previous_ma5, previous_ma15)
            ):
                return "BLOCKED_FINAL_TREND_DATA_INVALID"
            if trend != "UP":
                if not (is_relaxed_ma_entry or is_confirmed_outer_entry) or trend == "DOWN":
                    return "BLOCKED_LONG_KC_NOT_UP"
            if (
                entry_confirmation == "MA_CROSSOVER"
                and previous_ma5 > previous_ma15
                and entry_confirmation != "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                and not is_live_big_trigger
                and not is_continuation_entry
            ):
                return "BLOCKED_LONG_MA5_GOLDEN_CROSS_NOT_FRESH"
            current_row = frame.iloc[-1]
            current_middle = float(current_row.get("kc_middle", kc_middle))
            current_price = float(
                quote if quote is not None else current_row.get("close", 0.0)
            )
            if (not math.isfinite(current_middle) or current_middle <= 0
                    or not math.isfinite(current_price) or current_price <= 0):
                return "BLOCKED_LONG_KC_PRICE_DATA_INVALID"
            if current_price < current_middle:
                return "BLOCKED_LONG_PRICE_BELOW_KC_MIDDLE"
        else:
            if trend != "DOWN":
                if not (is_relaxed_ma_entry or is_confirmed_outer_entry) or trend == "UP":
                    return "BLOCKED_SHORT_KC_NOT_DOWN"

            latest_row = frame.iloc[-1]
            live_bar = (
                "is_closed" in frame
                and not bool(latest_row.get("is_closed", True))
            )
            try:
                atr = float(current["atr"])
                candle_open = float(
                    latest_row["open"] if live_bar else current["open"]
                )
                candle_price = float(
                    quote if live_bar and quote is not None
                    else latest_row.get("close", current["close"])
                    if live_bar
                    else current["close"]
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
            if not all(
                math.isfinite(value) and value > 0
                for value in (atr, candle_open, candle_price)
            ):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"

            from core.config import PIVOT_STRONG_BODY_ATR_MULT

            if (
                candle_price > candle_open
                and candle_price - candle_open
                >= PIVOT_STRONG_BODY_ATR_MULT * atr
            ):
                return "BLOCKED_SHORT_BULLISH_IMPULSE"

            live_ma5 = latest_row.get("ma5", latest_row.get("_wild_ma5"))
            if live_bar and live_ma5 is not None:
                try:
                    live_ma5 = float(live_ma5)
                except (TypeError, ValueError, OverflowError):
                    return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
                if math.isnan(live_ma5):
                    live_ma5 = None
                elif not math.isfinite(live_ma5) or live_ma5 <= 0:
                    return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
                if live_ma5 is not None and live_ma5 > ma5:
                    return "BLOCKED_SHORT_LIVE_MA5_TURNING_UP"

            prior_close = float(previous["close"])
            live_open = float(latest_row.get("open", current["open"]))
            current_price = float(
                quote if quote is not None else latest_row.get("close", current["close"])
            )
            if not all(
                math.isfinite(value) and value > 0
                for value in (prior_close, live_open, current_price)
            ):
                return "BLOCKED_SHORT_REVERSAL_DATA_INVALID"
            for average in (ma5, ma15):
                crossed_up_from_below = (
                    prior_close <= average < current_price
                    or (live_bar and live_open <= average < current_price)
                )
                if crossed_up_from_below:
                    return "BLOCKED_SHORT_PRICE_CROSSED_UP_MA"
        return None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return "BLOCKED_FINAL_TREND_DATA_INVALID"


def require_final_trend_alignment(
    frame, side, symbol, quote=None, *, entry_confirmation=None,
):
    from core.symbol_aliases import is_auto_entry_symbol

    if not is_auto_entry_symbol(symbol):
        return
    problem = final_trend_alignment_problem(
        frame,
        side,
        quote=quote,
        entry_confirmation=entry_confirmation,
        symbol=symbol,
    )
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def require_long_entry_gate(frame, side, symbol, quote=None):
    if str(side or "").upper() != "LONG":
        return
    from core.symbol_aliases import is_auto_entry_symbol

    if not is_auto_entry_symbol(symbol):
        return
    problem = final_trend_alignment_problem(frame, "LONG", quote=quote)
    if problem:
        raise ValueError("[FORBIDDEN_ENTRY] " + problem)


def require_macro_candle_structure(
    frame,
    side,
    quote,
    symbol,
    *,
    entry_pattern,
    structure_confirmation=None,
    structure_confirmed=False,
    channel_expanding=False,
    ignore_directional_entry_kc_location=False,
    strict=False,
):
    from core.gates.macro_candle_structure_gate import MacroCandleStructureGate
    from core.services.candle_data import closed_entry_candles

    try:
        closed = closed_entry_candles(frame)
        current = frame.iloc[-1] if not bool(frame.iloc[-1].get("is_closed", True)) else closed.iloc[-1]
        bar = {
            "open": float(current["open"]),
            "high": max(float(current["high"]), float(quote)),
            "low": min(float(current["low"]), float(quote)),
            "close": float(quote),
        }
        indicators = {
            "kc_upper": float(current["kc_upper"]),
            "kc_lower": float(current["kc_lower"]),
            "kc_middle": float(current["kc_middle"]),
            "ma15": float(current["ma15"]),
            "atr": float(current["atr"]),
        }
        allowed, reason = MacroCandleStructureGate(max_bias_atr=1.2).can_open(
            side,
            bar,
            indicators,
            symbol=None if strict else symbol,
            entry_pattern=entry_pattern,
            structure_confirmation=structure_confirmation,
            structure_confirmed=structure_confirmed,
            channel_expanding=channel_expanding,
            ignore_directional_entry_kc_location=ignore_directional_entry_kc_location,
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "[FORBIDDEN_ENTRY] MACRO_CANDLE_STRUCTURE_DATA_INVALID"
        ) from exc
    if not allowed:
        raise ValueError("[FORBIDDEN_ENTRY] MACRO_CANDLE_STRUCTURE_GATE: " + reason)


async def validate_account_entry(account, symbol, side, context):
    context = context if isinstance(context, dict) else {}
    source_name = str(context.get("source") or "").upper()
    initial_meta = context.get("meta")
    initial_meta = initial_meta if isinstance(initial_meta, dict) else {}
    lobster_entry_authority_hint = str(
        context.get("entry_authority")
        or initial_meta.get("entry_authority")
        or ""
    ).upper()
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    side_upper_entry = str(getattr(side, "value", side) or "").upper()
    if lobster_entry_authority_hint == "WAIT":
        from core.services.post_exit_reentry_guard import (
            _resolve_latest_close_facts,
            same_1m_exit_lock_problem,
        )
        wait_close_facts = (
            _resolve_latest_close_facts(account, symbol)
            if lobster_5m_policy_enabled(symbol) and side_upper_entry == "LONG"
            else {}
        )
        if wait_close_facts.get("closed_side") != "SHORT":
            wait_frame = None
            for key in ("raw_df", "entry_gate_frame", "frame"):
                wait_frame = context.get(key)
                if wait_frame is None:
                    wait_frame = initial_meta.get(key)
                if wait_frame is not None:
                    break
            if wait_frame is None:
                wait_frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
            wait_quote_timestamp = (
                context.get("quote_timestamp")
                or context.get("quote_timestamp_ms")
                or initial_meta.get("quote_timestamp")
                or initial_meta.get("quote_timestamp_ms")
            )
            wait_lock_problem = same_1m_exit_lock_problem(
                account, symbol, wait_frame, now_ms=wait_quote_timestamp,
            )
            if wait_lock_problem:
                raise ValueError("[FORBIDDEN_ENTRY] " + wait_lock_problem)
    manual_entry_hint = (
        context.get("manual_entry") in (True, "true", "TRUE")
        or context.get("is_manual") in (True, "true", "TRUE")
        or initial_meta.get("manual_entry") in (True, "true", "TRUE")
        or initial_meta.get("is_manual") in (True, "true", "TRUE")
        or source_name == "MANUAL"
        or str(initial_meta.get("source") or "").upper() == "MANUAL"
        or lobster_entry_authority_hint == "MANUAL"
    )
    if (
        lobster_5m_policy_enabled(symbol)
        and not manual_entry_hint
        and (lobster_entry_authority_hint != "WAIT" or side_upper_entry == "LONG")
    ):
        frame_1m = None
        for key in ("raw_df", "entry_gate_frame", "frame"):
            frame_1m = context.get(key)
            if frame_1m is None:
                frame_1m = initial_meta.get(key)
            if frame_1m is not None:
                break
        if frame_1m is None:
            frame_1m = getattr(account, "_channel_exit_frames", {}).get(symbol)
        frame_attrs = getattr(frame_1m, "attrs", {}) or {}
        frame_5m = context.get("frame_5m")
        if frame_5m is None:
            frame_5m = initial_meta.get("frame_5m")
        if frame_5m is None and isinstance(frame_attrs, dict):
            frame_5m = frame_attrs.get("df_5m")
        quote_timestamp = (
            context.get("quote_timestamp")
            or context.get("quote_timestamp_ms")
            or initial_meta.get("quote_timestamp")
            or initial_meta.get("quote_timestamp_ms")
        )
        # WAIT_1M authority fetches and validates fresh_frame in its dedicated branch below;
        # every other authority (including WAIT via non-WAIT_1M / DIRECT routes) is enforced here.
        is_dedicated_wait_1m = (
            lobster_entry_authority_hint == "WAIT"
            and source_name == "WAIT_1M"
            and str(context.get("entry_mode") or "").upper() == "CHANNEL_SWING"
        )
        if not is_dedicated_wait_1m:
            from core.services.post_exit_reentry_guard import (
                lobster_auto_entry_reentry_problem,
            )
            reentry_problem = lobster_auto_entry_reentry_problem(
                account,
                symbol,
                side_upper_entry,
                frame_1m,
                frame_5m,
                entry_authority=lobster_entry_authority_hint,
                now_ms=quote_timestamp,
            )
            if reentry_problem:
                raise ValueError("[FORBIDDEN_ENTRY] " + reentry_problem)
            if side_upper_entry == "LONG" and lobster_entry_authority_hint != "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE":
                _frame_3m_early = (
                    context.get("frame_3m")
                    or initial_meta.get("frame_3m")
                    or (frame_attrs.get("df_3m") if isinstance(frame_attrs, dict) else None)
                )
                if _frame_3m_early is None:
                    _cached_3m_early = getattr(account, "_macro_trend_frame_3m", {})
                    if isinstance(_cached_3m_early, dict):
                        _frame_3m_early = _cached_3m_early.get(symbol)
                _quote_long_raw = (
                    context.get("entry_gate_quote")
                    or initial_meta.get("entry_gate_quote")
                    or context.get("quote_price")
                    or initial_meta.get("quote_price")
                )
                await _enforce_lobster_long_firewall_async(
                    account,
                    symbol,
                    frame_1m,
                    _quote_long_raw,
                    frame_3m=_frame_3m_early,
                    wait_authority=getattr(account, "wait_entry_authority", None),
                    except_trigger_id=context.get("wait_trigger_id") or context.get("entry_authority_claim_id"),
                    now_ms=quote_timestamp,
                )
        # 防追空底線 + 順勢空回踩中軌帶拒空收線（僅空單）
        side_upper = side_upper_entry
        if side_upper == "SHORT":
            from core.services.lobster_5m_policy import (
                LOBSTER_CHASE_SHORT_LOWER_ATR,
                LOBSTER_EARLY_SHORT_UPPER_LOOKBACK,
                LOBSTER_SHORT_RETEST_MID_ATR,
            )
            from core.services.candle_data import closed_entry_candles
            entry_layer = "TREND"
            for _layer_key in ("lobster_3m1m_state_entry", "lobster_5m_state_entry"):
                _layer_state = initial_meta.get(_layer_key)
                if not isinstance(_layer_state, dict):
                    _layer_state = context.get(_layer_key)
                if isinstance(_layer_state, dict) and str(
                    _layer_state.get("entry_layer") or ""
                ).upper() in {"HIGH_REVERSAL", "TREND"}:
                    entry_layer = str(_layer_state.get("entry_layer")).upper()
                    break
            _quote_short_raw = (
                context.get("entry_gate_quote")
                or initial_meta.get("entry_gate_quote")
                or context.get("quote_price")
                or initial_meta.get("quote_price")
            )
            try:
                import pandas as pd
                _quote_short = float(_quote_short_raw)
                if (
                    isinstance(frame_1m, pd.DataFrame)
                    and not frame_1m.empty
                    and _quote_short > 0
                ):
                    _closed_short_df = closed_entry_candles(frame_1m)
                    _last_closed_short = _closed_short_df.iloc[-1]
                    _kc_lower_short = float(_last_closed_short["kc_lower"])
                    _kc_mid_short = float(_last_closed_short["kc_middle"])
                    _atr_short = float(_last_closed_short["atr"])
                    # 防追空底線：最新價貼近/跌穿 1M KC 下軌（過超賣）嚴禁追空
                    if _atr_short > 0 and (
                        _quote_short
                        <= _kc_lower_short
                        or _quote_short - _kc_lower_short
                        <= LOBSTER_CHASE_SHORT_LOWER_ATR * _atr_short
                    ):
                        raise ValueError(
                            "[FORBIDDEN_ENTRY] BLOCKED_LOBSTER_CHASE_SHORT_NEAR_LOWER"
                        )
                    # 順勢空（非高檔反轉空）：漏單補進必須等回踩中軌帶 + 拒空收線
                    if entry_layer != "HIGH_REVERSAL":
                        _retest_atr = LOBSTER_SHORT_RETEST_MID_ATR * _atr_short
                        _lookback = max(
                            2, int(LOBSTER_EARLY_SHORT_UPPER_LOOKBACK)
                        )
                        _recent_short = _closed_short_df.iloc[-_lookback:]
                        _band_high = _kc_mid_short + _retest_atr
                        _band_low = _kc_mid_short - _retest_atr
                        _touched_band = bool(
                            (
                                (_recent_short["low"] <= _band_high)
                                & (_recent_short["high"] >= _band_low)
                            ).any()
                        )
                        _rejected_bearish = bool(
                            float(_last_closed_short["close"])
                            < float(_last_closed_short["open"])
                        )
                        if not (_touched_band and _rejected_bearish):
                            raise ValueError(
                                "[FORBIDDEN_ENTRY] "
                                "BLOCKED_LOBSTER_SHORT_RETEST_MIDLINE_REQUIRED"
                            )
            except ValueError:
                raise
            except Exception:
                # 資料無效 Fail-Closed：無法驗證即禁止
                raise ValueError(
                    "[FORBIDDEN_ENTRY] BLOCKED_LOBSTER_SHORT_RETEST_DATA_INVALID"
                )
    if (
        not context.get("entry_method_authority")
        and source_name in {"", "TEST", "NORMAL", "MANUAL", "PAPER", "PAPER_ACCOUNT"}
        and lobster_entry_authority_hint != "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
    ):
        entry_gate_quote = context.get("entry_gate_quote")
        return {
            "type": "DIRECT_ACCOUNT_SIMULATION",
            "side": side,
            "entry_mode": "DIRECT",
            "entry_phase": "DIRECT_ACCOUNT_SIMULATION",
            "price": float(entry_gate_quote) if entry_gate_quote is not None else 0.0,
        }
    from core.symbol_aliases import is_auto_entry_symbol
    if not is_auto_entry_symbol(symbol):
        raise ValueError(
            "[FORBIDDEN_ENTRY] AUTOMATIC_ENTRY_SYMBOL_DISABLED: "
            + str(symbol)
        )
    from core.services.entry_methods import (
        ENTRY_METHODS,
        KC_BEARISH_PULLBACK_RESUMPTION,
        KC_DUAL_TREND_LOCATION,
        KC_OUTER_PIVOT_REVERSAL,
        THREE_BAR_PIVOT_REVERSAL,
        KC_TWO_BAR_BREAKOUT,
        KC_EARLY_MIDLINE_BREAK,
        MEME_GATE_ENTRY,
        MA5_MA15_CROSS,
        MTF_KC_STATE_MACHINE,
        POST_CLOSE_KC_REENTRY,
        revalidate_entry_method,
    )
    method = context.get("entry_method_authority")
    dual_trend_flip = (
        method == KC_DUAL_TREND_LOCATION
        and context.get("entry_method_allow_same_bar_after_close") is True
        and context.get("is_flip") is True
        and context.get("trigger") == "TRIGGER_DUAL_TREND_REVERSAL"
    )
    if dual_trend_flip:
        entry_state = getattr(account, "entry_filter_last", None)
        tickets = (
            entry_state.get("dual_trend_reversal_pending")
            if isinstance(entry_state, dict) else None
        )
        ticket = tickets.get(symbol) if isinstance(tickets, dict) else None
        source_position = ticket.get("source_position") if isinstance(ticket, dict) else None
        source_side = (
            str(source_position.get("side") or "").upper()
            if isinstance(source_position, dict) else ""
        )
        exit_reason = str(ticket.get("exit_reason") or "") if isinstance(ticket, dict) else ""
        actual_close = getattr(account, "last_closed_at", {}).get(symbol)
        from core.services.exits.authorized_position_exit import is_dual_trend_emergency_exit
        if (
            not isinstance(ticket, dict)
            or not exit_reason
            or is_dual_trend_emergency_exit(exit_reason)
            or source_side not in ("LONG", "SHORT")
            or source_side == str(side).upper()
            or actual_close is None
        ):
            raise ValueError("[FORBIDDEN_ENTRY] DUAL_TREND_FLIP_TICKET_INVALID")
    from core.config import is_entry_disabled
    if is_entry_disabled(symbol):
        raise ValueError("[FORBIDDEN_ENTRY] ENTRY_DISABLED_SYMBOL: " + symbol)
    context = context if isinstance(context, dict) else {}
    context_meta = context.get("meta")
    lobster_context = context_meta if isinstance(context_meta, dict) else context
    from core.services.lobster_5m_policy import (
        lobster_5m_policy_enabled,
        lobster_last_entry_5m_bar_ms,
        lobster_quote_timestamp_is_fresh,
        lobster_5m_state_entry_authorized,
    )
    lobster_entry_authority = str(
        lobster_context.get("entry_authority")
        or context.get("entry_authority")
        or "",
    ).upper()
    if (
        lobster_5m_policy_enabled(symbol)
        and lobster_entry_authority == "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
    ):
        normalized_side = str(getattr(side, "value", side) or "").upper()
        if normalized_side not in ("LONG", "SHORT"):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_INVALID_SIDE")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_ACCOUNT_STATE_BLOCK")
        if (
            getattr(account, "system_emergency_halt", False)
            or getattr(account, "is_halted", False)
            or getattr(account, "manual_review", False)
            or getattr(account, "reconciliation_required", False)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_ACCOUNT_HALTED")
        frame_1m = None
        for key in ("raw_df", "entry_gate_frame", "frame"):
            candidate = lobster_context.get(key)
            if candidate is not None:
                frame_1m = candidate
                break
        if frame_1m is None:
            frame_1m = getattr(account, "_channel_exit_frames", {}).get(symbol)
        frame_3m = lobster_context.get("frame_3m")
        if frame_3m is None:
            cached_3m = getattr(account, "_macro_trend_frame_3m", {})
            frame_3m = cached_3m.get(symbol) if isinstance(cached_3m, dict) else None
        frame_5m = lobster_context.get("frame_5m")
        if frame_5m is None:
            frame_5m = context.get("frame_5m")
        if frame_5m is None:
            frame_attrs = getattr(frame_1m, "attrs", {}) or {}
            frame_5m = frame_attrs.get("df_5m") if isinstance(frame_attrs, dict) else None
        supplied = (
            lobster_context.get("lobster_3m1m_state_entry")
            or lobster_context.get("lobster_5m_state_entry")
            or context.get("lobster_3m1m_state_entry")
            or context.get("lobster_5m_state_entry")
        )
        try:
            price = float(
                context.get("entry_gate_quote")
                or lobster_context.get("entry_gate_quote")
                or context.get("quote_price")
                or lobster_context.get("quote_price")
                or 0.0
            )
        except (TypeError, ValueError, OverflowError):
            price = 0.0
        quote_timestamp = (
            lobster_context.get("quote_timestamp")
            or context.get("quote_timestamp")
            or lobster_context.get("quote_timestamp_ms")
            or context.get("quote_timestamp_ms")
        )
        if (
            not isinstance(supplied, dict)
            or not math.isfinite(price)
            or price <= 0
            or not lobster_quote_timestamp_is_fresh(quote_timestamp)
            or not lobster_5m_state_entry_authorized(
                supplied,
                normalized_side,
                frame_1m=frame_1m,
                frame_3m=frame_3m,
                frame_5m=frame_5m,
                quote=price,
                quote_timestamp=quote_timestamp,
                last_entry_5m_bar_ms=lobster_last_entry_5m_bar_ms(
                    account, symbol,
                ),
                symbol=symbol,
            )
        ):
            raise ValueError("[FORBIDDEN_ENTRY] LOBSTER_5M_FINAL_REVALIDATION_FAILED")
        if normalized_side == "LONG" and not manual_entry_hint:
            await _enforce_lobster_long_firewall_async(
                account,
                symbol,
                frame_1m,
                price,
                frame_3m=frame_3m,
                wait_authority=getattr(account, "wait_entry_authority", None),
                now_ms=quote_timestamp,
            )
        logger.info(
            "LOBSTER_5M_ENTRY_FIREWALL_PASS symbol=%s side=%s bar=%s",
            symbol, side, supplied.get("candle_bar_id"),
        )
        return {
            "type": lobster_entry_authority,
            "side": normalized_side,
            "entry_mode": "CHANNEL_SWING",
            "entry_phase": lobster_entry_authority,
            "confirmation_bar_id": supplied.get("candle_bar_id"),
            "entry_atr": supplied.get("atr"),
            "price": price,
        }
    from core.symbol_aliases import is_meme_breakout_symbol
    fresh_meme_frame = None
    if is_meme_breakout_symbol(symbol) and context.get("entry_authority") != "WAIT":
        from core.gates.master_gate_funnel import evaluate_meme_entry_frame
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError("[FORBIDDEN_ENTRY] MEME_GATE_FRESH_DATA_REQUIRED")
        fresh_meme_frame = provider(symbol)
        if hasattr(fresh_meme_frame, "__await__"):
            fresh_meme_frame = await fresh_meme_frame
        import pandas as pd
        if not isinstance(fresh_meme_frame, pd.DataFrame) or fresh_meme_frame.empty:
            # Thin meme books can stall the WS/REST settlement re-read. Reuse the
            # scan's settlement-verified frame; the gate still enforces its age.
            scanned = context.get("entry_gate_frame")
            current_minute_ms = math.floor(time.time() / 60) * 60_000
            try:
                from core.services.candle_data import closed_entry_candles
                scanned_closed = (
                    closed_entry_candles(scanned)
                    if isinstance(scanned, pd.DataFrame) and not scanned.empty else None
                )
                same_bar = (
                    scanned_closed is not None and not scanned_closed.empty
                    and float(scanned_closed.iloc[-1]["timestamp"]) == current_minute_ms - 60_000
                )
            except (KeyError, TypeError, ValueError):
                same_bar = False
            if same_bar and scanned.attrs.get("entry_finality_verified") is True:
                logger.warning(
                    "MEME_GATE_FRESH_FRAME_FALLBACK symbol=%s side=%s", symbol, side,
                )
                fresh_meme_frame = scanned
            else:
                raise ValueError("[FORBIDDEN_ENTRY] MEME_GATE_FRESH_FRAME_UNAVAILABLE")
        pv_bypass_meme_kc_lock = False
        if context.get("is_peak_valley_inflection") or context.get("is_pv_flip"):
            from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
            pv_res = evaluate_peak_valley_inflection_entry(
                fresh_meme_frame,
                live_price=context.get("entry_gate_quote"),
                symbol=symbol,
                require_directional_candle=True,
            )
            pv_bypass_meme_kc_lock = (pv_res.get("action") == f"OPEN_{side}" and not pv_res.get("is_consolidation"))
            if not pv_bypass_meme_kc_lock and context.get("is_pv_flip"):
                from core.services.low_latency_exit import verify_pv_flip_entry_authority
                pv_bypass_meme_kc_lock = verify_pv_flip_entry_authority(
                    fresh_meme_frame,
                    side=side,
                    live_price=float(context.get("entry_gate_quote") or 0.0),
                    context=context,
                    symbol=symbol,
                )
        if not pv_bypass_meme_kc_lock and method != MTF_KC_STATE_MACHINE:
            meme_gate = evaluate_meme_entry_frame(
                fresh_meme_frame, symbol, side, context.get("entry_gate_quote"),
                last_closed_at=(
                    None if dual_trend_flip
                    else getattr(account, "last_closed_at", {}).get(symbol)
                ),
                macro_trend=context.get("macro_trend"),
                allow_kc_location_override=method == KC_DUAL_TREND_LOCATION,
                allow_bearish_pullback_override=(
                    method == KC_BEARISH_PULLBACK_RESUMPTION
                ),
            )
            if not meme_gate.can_execute:
                raise ValueError("[FORBIDDEN_ENTRY] " + meme_gate.reason)
    if method in ENTRY_METHODS and context.get("entry_authority") != "WAIT":
        firewall_authority = (
            "KC_OUTER_PIVOT" if method in (KC_OUTER_PIVOT_REVERSAL, THREE_BAR_PIVOT_REVERSAL) else method
        )
        if (
            side not in ("LONG", "SHORT")
            or symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_FRESH_DATA_REQUIRED")
        actual_close = getattr(account, "last_closed_at", {}).get(symbol)
        if actual_close is not None:
            try:
                claimed_close = float(context.get("entry_method_last_exit_timestamp"))
                actual_close = float(actual_close)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_CLOSE_IDENTITY_INVALID") from exc
            if not (
                math.isfinite(actual_close) and math.isfinite(claimed_close)
                and actual_close > 0 and claimed_close >= actual_close
            ):
                raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_PREVIOUS_CLOSE_CHANGED")
        fresh_frame = fresh_meme_frame if fresh_meme_frame is not None else provider(symbol)
        if hasattr(fresh_frame, "__await__"):
            fresh_frame = await fresh_frame
        if str(context.get("entry_authority") or "").upper() != "WAIT":
            import pandas as pd

            def cached_htf_frame(context_key, cache_name):
                supplied = context.get(context_key)
                if isinstance(supplied, pd.DataFrame) and not supplied.empty:
                    return supplied
                cache = getattr(account, cache_name, None)
                cached = cache.get(symbol) if isinstance(cache, dict) else None
                return cached if isinstance(cached, pd.DataFrame) and not cached.empty else None

            frame_5m = cached_htf_frame("frame_5m", "_macro_trend_frame_5m")
            frame_15m = cached_htf_frame("frame_15m", "_macro_trend_frame_15m")
            from core.gates.htf_trend_lock import validate_htf_entry_trend

            htf_allowed, htf_reason, _ = validate_htf_entry_trend(
                fresh_frame,
                side,
                frame_5m=frame_5m,
                frame_15m=frame_15m,
            )
            if not htf_allowed:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] HTF_CYCLE_START_REVALIDATION: "
                    + htf_reason
                )
        method_quote = context.get("entry_gate_quote")
        if method in (KC_TWO_BAR_BREAKOUT, MTF_KC_STATE_MACHINE):
            quote_provider = getattr(account, "wait_quote_provider", None)
            if not callable(quote_provider):
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_PROVIDER_REQUIRED"
                )
            try:
                quote_snapshot = quote_provider(symbol)
                method_quote = float(quote_snapshot["price"])
                observed_at = float(quote_snapshot["observed_at"])
                from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
                quote_fresh = (
                    math.isfinite(method_quote)
                    and method_quote > 0
                    and math.isfinite(observed_at)
                    and 0 <= time.monotonic() - observed_at
                    <= WATCHDOG_MAX_TIMEOUT_SECONDS
                )
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_INVALID"
                ) from exc
            if not quote_fresh:
                raise ValueError(
                    f"[FORBIDDEN_ENTRY] {firewall_authority}_LIVE_QUOTE_STALE"
                )
            context["entry_gate_quote"] = method_quote
        if method == MTF_KC_STATE_MACHINE:
            if (
                not isinstance(fresh_frame, pd.DataFrame)
                or fresh_frame.empty
                or fresh_frame.attrs.get("entry_finality_verified") is not True
                or fresh_frame.attrs.get("timeframe_ms") != 60_000
            ):
                raise ValueError("[FORBIDDEN_ENTRY] MTF_KC_FRESH_FRAME_UNVERIFIED")
            from core.services.mtf_kc_state_machine import (
                close_in_current_live_1m_bar,
                mtf_cycle_reverse_reentry_ticket_valid,
            )

            same_bar_close = close_in_current_live_1m_bar(fresh_frame, actual_close)
            if same_bar_close is None:
                raise ValueError("[FORBIDDEN_ENTRY] MTF_KC_CLOSE_BAR_ID_INVALID")
            same_bar_reverse = (
                context.get("entry_method_allow_same_bar_after_close") is True
                and context.get("mtf_cycle_reverse_after_close") is True
                and mtf_cycle_reverse_reentry_ticket_valid(
                    account, symbol, side, fresh_frame,
                )
            )
            if same_bar_close and not same_bar_reverse:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] MTF_KC_REENTRY_AFTER_CLOSE_SAME_1M_BAR"
                )
            context["entry_gate_frame"] = fresh_frame
        allowed, reason = revalidate_entry_method(
            fresh_frame, symbol=symbol, side=side,
            quote=method_quote, context=context,
            final_submission=True,
        )
        if not allowed:
            raise ValueError(f"[FORBIDDEN_ENTRY] {firewall_authority}_REVALIDATION: " + reason)
        if method == KC_TWO_BAR_BREAKOUT:
            signal_code = str(context.get("entry_signal_code") or "")
            if signal_code != f"KC_2BAR_CONFIRM_{side}":
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC_TWO_BAR_BREAKOUT_SIGNAL_SIDE_MISMATCH"
                )
            final_decision = evaluate_entry_contract(
                fresh_frame,
                price=method_quote,
                code=signal_code,
                account=account,
                symbol=symbol,
            )
            if final_decision is None or final_decision.get("side") != side:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC_TWO_BAR_BREAKOUT_LATEST_MARKET_REVALIDATION_FAILED"
                )
        if method == MTF_KC_STATE_MACHINE:
            from core.services.mtf_kc_state_machine import evaluate_mtf_entry

            final_evaluation = evaluate_mtf_entry(
                fresh_frame,
                context.get("frame_15m"),
                quote=method_quote,
                side=side,
                pending_candidate=context.get("mtf_pending_candidate"),
            )
            if not final_evaluation.get("allowed"):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] MTF_KC_FINAL_REVALIDATION: "
                    + str(final_evaluation.get("reason"))
                )
            breakout_entry = (
                final_evaluation.get("reason") == "MTF_KC_BREAKOUT_ENTRY"
            )
            from core.gates.macro_candle_structure_gate import (
                MTF_KC_DIRECTIONAL_ENTRY,
            )
            require_macro_candle_structure(
                fresh_frame,
                side,
                method_quote,
                symbol,
                entry_pattern="BREAKOUT" if breakout_entry else "CONTINUATION",
                structure_confirmation=(
                    "KC_OUTER_BREAKOUT" if breakout_entry
                    else MTF_KC_DIRECTIONAL_ENTRY
                ),
                structure_confirmed=True,
                channel_expanding=breakout_entry,
                strict=True,
            )
            logger.info(
                "MTF_KC_PREORDER_PASS symbol=%s side=%s price=%s open=%s",
                symbol, side, method_quote, final_evaluation["open"],
            )
            return {
                "type": method,
                "side": side,
                "entry_mode": "WILD_SWING",
                "entry_phase": method,
                "confirmation_bar_id": context["entry_method_bar_id"],
                "price": float(method_quote),
                "entry_atr": float(final_evaluation["ltf_atr"]),
                "mtf_evaluation": final_evaluation,
            }
        logger.info(
            "%s_FIREWALL_PASS symbol=%s side=%s event=%s",
            firewall_authority, symbol, side, context.get("entry_method_event_id"),
        )
        return {
            "type": method, "side": side,
            "entry_mode": "WILD_SWING", "entry_phase": method,
            "confirmation_bar_id": context["entry_method_bar_id"],
            "price": float(method_quote),
            **(
                {"pending_signal_id": final_decision["pending_signal_id"]}
                if method == KC_TWO_BAR_BREAKOUT
                else {}
            ),
        }

    def finite_bar_id(value):
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None

    if context.get("entry_authority") == "KC2BAR":
        if (
            str(context.get("entry_mode") or "").upper() != "CHANNEL_SWING"
            or context.get("source") != "KC2BAR_1M"
            or side not in ("LONG", "SHORT")
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_AUTHORITY_CONTEXT_INVALID")
        signal = context.get("kc2bar_signal")
        claim_id = str(context.get("entry_authority_claim_id") or "")
        client_order_id = str(context.get("entry_client_order_id") or "")
        if (
            not isinstance(signal, dict)
            or signal.get("side") != side
            or signal.get("type") != f"KC_2BAR_CONFIRM_{side}"
            or signal.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
            or not claim_id
            or not client_order_id
            or context.get("kc2bar_signal_id") != claim_id
            or client_order_id != "KC2BAR" + claim_id[:30]
            or context.get("position_uuid")
            != WaitEntryAuthority.position_uuid_for_trigger(claim_id)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_IDENTITY_INVALID")
        expected_signal_id = hashlib.sha256(
            (
                f"KC2BAR|{WaitEntryAuthority.canonical_symbol(symbol)}|{side}|"
                f"{signal.get('breakout_bar_id')}|"
                f"{signal.get('pair_confirmation_bar_id')}|"
                f"{signal.get('confirmation_bar_id')}"
            ).encode("utf-8"),
        ).hexdigest()
        if expected_signal_id != claim_id:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_IDENTITY_INVALID")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_ACCOUNT_STATE_BLOCK")
        authority = getattr(account, "wait_entry_authority", None)
        provider = getattr(account, "entry_frame_provider", None)
        quote_provider = getattr(account, "wait_quote_provider", None)
        if (
            authority is None
            or not callable(provider)
            or not callable(quote_provider)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_REVALIDATION_PROVIDER_MISSING")
        if hasattr(account, "last_sync_at"):
            try:
                await account.refresh(force=True)
            except Exception as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] KC2BAR_POSITION_RECONCILIATION_FAILED"
                ) from exc
            if (
                symbol in getattr(account, "positions", {})
                or symbol in getattr(account, "closing_lock", set())
                or symbol in getattr(account, "pending_limit_orders", {})
            ):
                raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_ACCOUNT_STATE_BLOCK")
        try:
            fresh_frame = await provider(symbol)
        except Exception as exc:
            raise ValueError(
                "[FORBIDDEN_ENTRY] KC2BAR_MARKET_DATA_REFRESH_FAILED"
            ) from exc
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms") != 60_000
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_UNVERIFIED_MARKET_DATA")
        try:
            quote_snapshot = quote_provider(symbol)
            quote = float(quote_snapshot["price"])
            observed_at = float(quote_snapshot["observed_at"])
            from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
            quote_fresh = (
                math.isfinite(quote)
                and quote > 0
                and math.isfinite(observed_at)
                and 0 <= time.monotonic() - observed_at
                <= WATCHDOG_MAX_TIMEOUT_SECONDS
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_QUOTE_INVALID") from exc
        if not quote_fresh:
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_QUOTE_STALE")
        require_final_trend_alignment(
            fresh_frame,
            side,
            symbol,
            quote=quote,
            entry_confirmation="CONFIRMED_2BAR_BREAKOUT",
        )

        code = f"KC_2BAR_CONFIRM_{side}"
        decision = evaluate_entry_contract(
            fresh_frame,
            price=quote,
            code=code,
            account=account,
            symbol=symbol,
        )
        try:
            breakout_bar_id = int(float(decision["breakout_bar_id"]))
            confirmation_bar_id = int(float(decision["pair_confirmation_bar_id"]))
            live_bar_id = int(float(decision["confirmation_bar_id"]))
            signal_id = hashlib.sha256(
                (
                    f"KC2BAR|{WaitEntryAuthority.canonical_symbol(symbol)}|{side}|{breakout_bar_id}|"
                    f"{confirmation_bar_id}|{live_bar_id}"
                ).encode("utf-8"),
            ).hexdigest()
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_STALE_OR_INVALID")
        position_verified = isinstance(getattr(account, "positions", None), dict)
        if hasattr(account, "last_sync_at"):
            position_verified = (
                position_verified
                and time.time() - float(account.last_sync_at) <= 5.0
            )
        if (
            not isinstance(decision, dict)
            or decision.get("action") != "ENTER"
            or decision.get("side") != side
            or decision.get("type") != code
            or decision.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
            or signal_id != claim_id
            or breakout_bar_id != int(signal["breakout_bar_id"])
            or confirmation_bar_id != int(signal["pair_confirmation_bar_id"])
            or live_bar_id != int(signal["confirmation_bar_id"])
            or not authority.is_external_claim_valid(
                claim_id,
                symbol,
                side,
                live_bar_id,
                breakout_bar_id,
                client_order_id,
            )
            or authority.has_unknown_claims(except_trigger_id=claim_id)
            or not position_verified
        ):
            raise ValueError("[FORBIDDEN_ENTRY] KC2BAR_SIGNAL_STALE_OR_INVALID")
        require_macro_candle_structure(
            fresh_frame,
            side,
            quote,
            symbol,
            entry_pattern="BREAKOUT",
            structure_confirmation="KC_OUTER_BREAKOUT",
            channel_expanding=True,
        )
        logger.info(
            "KC2BAR_ENTRY_FIREWALL_PASS symbol=%s side=%s trigger=%s",
            symbol, side, claim_id,
        )
        return {
            **decision,
            "side": side,
            "entry_mode": "CHANNEL_SWING",
            "price": quote,
            "entry_atr": float(decision["entry_atr"]),
        }

    if context.get("entry_authority") == "WAIT":
        if (
            str(context.get("entry_mode") or "").upper() != "CHANNEL_SWING"
            or context.get("source") != "WAIT_1M"
            or side not in ("LONG", "SHORT")
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_AUTHORITY_CONTEXT_INVALID")
        trigger = context.get("wait_trigger")
        trigger_id = str(context.get("wait_trigger_id") or "")
        authority = getattr(account, "wait_entry_authority", None)
        if authority is None:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_REVALIDATION_PROVIDER_MISSING")
        if (
            not isinstance(trigger, dict)
            or trigger.get("trigger_id") != trigger_id
            or trigger.get("symbol") != symbol
            or trigger.get("side") != side
            or not trigger_id
            or context.get("wait_client_order_id") != "WAIT" + trigger_id[:32]
            or context.get("entry_authority_claim_id") != trigger_id
            or context.get("entry_client_order_id")
            != context.get("wait_client_order_id")
            or trigger.get("position_uuid")
            != authority.position_uuid_for_trigger(trigger_id)
            or context.get("position_uuid")
            != authority.position_uuid_for_trigger(trigger_id)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_TRIGGER_IDENTITY_INVALID")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        quote_provider = getattr(account, "wait_quote_provider", None)
        if authority is None or not callable(provider) or not callable(quote_provider):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_REVALIDATION_PROVIDER_MISSING")
        if hasattr(account, "last_sync_at"):
            try:
                await account.refresh(force=True)
            except Exception as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WAIT_POSITION_RECONCILIATION_FAILED"
                ) from exc
            if (
                symbol in getattr(account, "positions", {})
                or symbol in getattr(account, "closing_lock", set())
                or symbol in getattr(account, "pending_limit_orders", {})
            ):
                raise ValueError("[FORBIDDEN_ENTRY] WAIT_ACCOUNT_STATE_BLOCK")
        try:
            fresh_frame = await provider(symbol)
        except Exception as exc:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_MARKET_DATA_REFRESH_FAILED") from exc
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms") != 60_000
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_UNVERIFIED_MARKET_DATA")
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(fresh_frame)
        if closed.empty or len(closed) < 2 or "is_closed" not in fresh_frame:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_CLOSED_CANDLES_INVALID")
        live_row = fresh_frame.iloc[-1]
        if bool(live_row.get("is_closed", True)):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_LIVE_CANDLE_MISSING")
        required = ("timestamp", "open", "high", "low", "close", "atr")
        if any(field not in closed or field not in fresh_frame for field in required):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_MARKET_FIELDS_MISSING")
        closed_rows = closed.tail(2).to_dict("records")
        for row in closed_rows:
            row["is_closed"] = True
        live_candle = live_row.to_dict()
        live_candle["is_closed"] = False
        live_candle["atr"] = float(closed.iloc[-1]["atr"])
        quote_snapshot = quote_provider(symbol)
        if not isinstance(quote_snapshot, dict):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_MISSING")
        try:
            quote = float(quote_snapshot["price"])
            observed_at = float(quote_snapshot["observed_at"])
            from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS
            quote_fresh = (
                math.isfinite(quote)
                and quote > 0
                and math.isfinite(observed_at)
                and 0 <= time.monotonic() - observed_at
                <= WATCHDOG_MAX_TIMEOUT_SECONDS
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_INVALID") from exc
        if not quote_fresh:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_QUOTE_STALE")
        from core.services.post_exit_reentry_guard import (
            _resolve_latest_close_facts,
            same_1m_exit_lock_problem,
        )
        _wait_flip_facts = (
            _resolve_latest_close_facts(account, symbol)
            if lobster_5m_policy_enabled(symbol) and side == "LONG"
            else {}
        )
        if _wait_flip_facts.get("closed_side") != "SHORT":
            same_bar_problem = same_1m_exit_lock_problem(
                account,
                symbol,
                fresh_frame,
                current_bar_open_ms=live_candle.get("timestamp"),
            )
            if same_bar_problem:
                raise ValueError("[FORBIDDEN_ENTRY] " + same_bar_problem)
        live_candle["high"] = max(float(live_candle["high"]), quote)
        live_candle["low"] = min(float(live_candle["low"]), quote)
        position_verified = isinstance(getattr(account, "positions", None), dict)
        if hasattr(account, "last_sync_at"):
            position_verified = (
                position_verified
                and time.time() - float(account.last_sync_at) <= 5.0
            )
        if (
            authority.has_unknown_claims(except_trigger_id=trigger_id)
            or not authority.is_order_identity_bound(
                trigger_id,
                str(context.get("wait_client_order_id") or ""),
            )
            or not authority.revalidate_claim(
            trigger,
            closed_rows,
            live_candle,
            quote,
            quote_fresh=quote_fresh,
            position_open=symbol in getattr(account, "positions", {}),
            authoritative_position_state=position_verified,
            )
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_TRIGGER_STALE_OR_INVALID")
        latest_atr = finite_bar_id(closed.iloc[-1]["atr"])
        if latest_atr is None or latest_atr <= 0:
            raise ValueError("[FORBIDDEN_ENTRY] WAIT_ATR_INVALID")
        # 最高防火牆否決權：所有 WAIT_ENTRY 轉為 龙虾/USDT 開多或開空請求一律經過 final_entry_gate()，嚴禁任何旁路或盤中搶跑！
        if lobster_5m_policy_enabled(symbol) and side in {"LONG", "SHORT"} and not manual_entry_hint:
            wait_frame_3m = context.get("frame_3m") or initial_meta.get("frame_3m")
            if wait_frame_3m is None and isinstance(getattr(fresh_frame, "attrs", None), dict):
                wait_frame_3m = fresh_frame.attrs.get("df_3m")
            if wait_frame_3m is None:
                cached_3m = getattr(account, "_macro_trend_frame_3m", {})
                if isinstance(cached_3m, dict):
                    wait_frame_3m = cached_3m.get(symbol)
            wait_frame_5m = context.get("frame_5m") or initial_meta.get("frame_5m")
            if wait_frame_5m is None and isinstance(getattr(fresh_frame, "attrs", None), dict):
                wait_frame_5m = fresh_frame.attrs.get("df_5m")
            _fg_ok, _fg_code, _fg_zh, _fg_det = final_entry_gate(
                side,
                closed,
                wait_frame_3m,
                quote,
                closed_5m=wait_frame_5m,
                has_active_position=symbol in getattr(account, "positions", {}),
                open_orders_count=len(getattr(account, "open_orders", {}) or {}),
                current_bar_open_ms=int(live_candle.get("timestamp") or 0),
                now_ms=int(time.time() * 1000),
            )
            if not _fg_ok:
                logger.warning(
                    "🚫 [FINAL_ENTRY_GATE_BLOCKED] source=WAIT_ENTRY symbol=%s side=%s code=%s zh=%s",
                    symbol, side, _fg_code, _fg_zh,
                )
                raise ValueError(f"[FORBIDDEN_ENTRY] {_fg_code}")
        logger.info(
            "WAIT_ENTRY_FIREWALL_PASS symbol=%s side=%s trigger=%s",
            symbol, side, trigger_id,
        )
        return {
            "type": "WAIT_LIVE_BIG_TRIGGER",
            "side": side,
            "entry_mode": "CHANNEL_SWING",
            "entry_phase": "WAIT_LIVE_BIG_TRIGGER",
            "confirmation_bar_id": int(trigger["live_bar_id"]),
            "entry_atr": latest_atr,
            "price": quote,
        }

    if str(context.get("entry_mode") or "").upper() == "WILD_SWING":
        if context.get("source") not in ("WILD_SWING_1M", "UNIFIED_PIPELINE"):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SOURCE_INVALID")
        if side not in ("LONG", "SHORT"):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_INVALID_SIDE")
        if (
            symbol in getattr(account, "positions", {})
            or symbol in getattr(account, "closing_lock", set())
            or symbol in getattr(account, "pending_limit_orders", {})
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_ACCOUNT_STATE_BLOCK")
        provider = getattr(account, "entry_frame_provider", None)
        if not callable(provider):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MISSING_FRESH_MARKET_DATA")
        fresh_frame = context.get("entry_gate_frame")
        if fresh_frame is None:
            timeframe_ms = int(context.get("entry_timeframe_ms") or 60_000)
            try:
                fresh_frame = await provider(symbol, timeframe_ms=timeframe_ms)
            except TypeError:
                fresh_frame = await provider(symbol)
        if (
            fresh_frame is None
            or fresh_frame.empty
            or not fresh_frame.attrs.get("entry_finality_verified")
            or fresh_frame.attrs.get("timeframe_ms")
            != int(context.get("entry_timeframe_ms") or 60_000)
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_UNVERIFIED_CLOSED_CANDLES")

        from core.services.strategies.wild_swing_strategy import WildSwingStrategy
        live_row = fresh_frame.iloc[-1]
        tick_price = None
        if "is_closed" in fresh_frame and not bool(live_row["is_closed"]):
            try:
                tick_price = float(live_row["close"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_QUOTE_INVALID"
                ) from exc
            if not math.isfinite(tick_price) or tick_price <= 0:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_QUOTE_INVALID"
                )
        signal = WildSwingStrategy().evaluate_entry(
            symbol,
            fresh_frame,
            side,
            tick_price=tick_price,
            expected_wick_bar_id=context.get("wick_trigger_bar_id"),
        )
        allowed_confirmations = set(PURE_MATH_ENTRY_CONFIRMATIONS) | {
            "KC_OUTER_BREAKOUT",
            "OUTSIDE_CHANNEL_CONTINUATION",
            "PROFIT_LOCK_CONTINUATION",
            "MA5_MA15_1M_CROSS",
            "MID_LINE_BREAKDOWN",
            "MID_LINE_BREAKOUT",
            "DIP_SNIPER",
            "MEME_PEAK_HUNTER",
            "MA_CROSSOVER",
            "BREAKOUT",
            "CONTINUATION",
            "INSTANT_BREAKOUT_INSIDE",
            "CONFIRMED_2BAR_BREAKOUT",
            "CONTINUATION_OUTSIDE_KC",
            "INSTANT_BURST_BREAKOUT",
            "SCALPING_1M_BREAKOUT",
        }
        if signal is None:
            confirmation = str(context.get("structure_confirmation") or context.get("entry_pattern") or "").upper()
            if confirmation in allowed_confirmations or confirmation in {
                "MID_LINE_BREAKDOWN", "MID_LINE_BREAKOUT", "DIP_SNIPER",
                "MEME_PEAK_HUNTER", "BREAKOUT", "CONFIRMED_2BAR_BREAKOUT",
                "CONTINUATION_OUTSIDE_KC", "INSTANT_BREAKOUT_INSIDE",
                "INSTANT_BURST_BREAKOUT", "MA_CROSSOVER", "MA5_MA15_1M_CROSS",
                "CONTINUATION", "SCALPING_1M_BREAKOUT",
            }:
                bar_id_val = (
                    context.get("channel_confirmation_bar_id")
                    or (context.get("dual_tf_meta", {}).get("bar_id") if isinstance(context.get("dual_tf_meta"), dict) else None)
                    or context.get("candidate_bar_id")
                )
                from core.services.candle_data import closed_entry_candles

                closed_signal_bars = closed_entry_candles(fresh_frame)
                if len(closed_signal_bars) < 2:
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INSUFFICIENT"
                    )
                current_closed = closed_signal_bars.iloc[-1]
                previous_closed = closed_signal_bars.iloc[-2]
                try:
                    ma5_current = float(current_closed["ma5"])
                    ma5_previous = float(previous_closed["ma5"])
                    kc_middle_current = float(current_closed["kc_middle"])
                    kc_middle_previous = float(previous_closed["kc_middle"])
                    current_width = float(current_closed["kc_upper"]) - float(current_closed["kc_lower"])
                    previous_width = float(previous_closed["kc_upper"]) - float(previous_closed["kc_lower"])
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INVALID"
                    ) from exc
                if not all(math.isfinite(value) for value in (
                    ma5_current, ma5_previous, kc_middle_current,
                    kc_middle_previous, current_width, previous_width,
                )):
                    raise ValueError(
                        "[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_DATA_INVALID"
                    )
                signal = {
                    "side": side,
                    "structure_confirmation": confirmation,
                    "structure_confirmed": True,
                    "channel_expanding": current_width > previous_width,
                    "entry_pattern": context.get("entry_pattern", confirmation),
                    "reason": context.get("entry_signal_code", confirmation),
                    "is_intrabar": context.get("is_intrabar") is True,
                    "bar_id": bar_id_val,
                    "wick_trigger_bar_id": context.get("wick_trigger_bar_id"),
                    "close": float(fresh_frame.iloc[-1]["close"]),
                    "ma5_current": ma5_current,
                    "ma5_previous": ma5_previous,
                    "kc_middle_current": kc_middle_current,
                    "kc_middle_previous": kc_middle_previous,
                }
            else:
                raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_STALE_OR_INVALID")
        if signal.get("structure_confirmation") not in allowed_confirmations:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_TWO_BAR_KC_GATE_REQUIRED"
            )
        from core.gates.entry_pattern_permitted_gate import EntryPatternPermittedGate

        pattern_allowed, pattern_reason = EntryPatternPermittedGate.check_signal(signal)
        if not pattern_allowed:
            raise ValueError(
                "[FORBIDDEN_ENTRY] " + pattern_reason
            )
        signal_pattern = EntryPatternPermittedGate.normalize(
            signal.get("entry_pattern") or signal.get("entry_signal_mode")
        )
        if signal_pattern is None:
            raise ValueError(
                "[FORBIDDEN_ENTRY] REJECT_UNAUTHORIZED_ENTRY_PATTERN"
            )
        expected = context.get("dual_tf_meta")
        expected_bar = expected.get("bar_id") if isinstance(expected, dict) else None
        expected_pattern = EntryPatternPermittedGate.normalize(
            context.get("entry_pattern")
        )
        signal_bar_id = finite_bar_id(signal.get("bar_id"))
        expected_bar_id = finite_bar_id(expected_bar)
        confirmation_bar_id = finite_bar_id(
            context.get("channel_confirmation_bar_id")
        )
        expected_wick_bar_id = finite_bar_id(
            context.get("wick_trigger_bar_id")
        )
        signal_wick_bar_id = finite_bar_id(
            signal.get("wick_trigger_bar_id")
        )
        signal_code_confirmation = {
            "WILD_SWING_INSTANT_BREAKOUT_INSIDE_ENTRY": {INSTANT_BREAKOUT_INSIDE},
            "WILD_SWING_CONFIRMED_2BAR_BREAKOUT_ENTRY": {CONFIRMED_2BAR_BREAKOUT},
            "WILD_SWING_TREND_CONTINUATION": {
                "CONTINUATION", CONTINUATION_OUTSIDE_KC,
                "OUTSIDE_CHANNEL_CONTINUATION",
            },
            "WILD_SWING_MA_CROSSOVER_ENTRY": {"MA_CROSSOVER"},
            "WILD_SWING_MA_CROSSOVER_WICK_FOLLOW_THROUGH_ENTRY": {"MA_CROSSOVER"},
        }
        expected_confirmations = signal_code_confirmation.get(
            str(context.get("entry_signal_code") or "").upper()
        )
        stale_fields = []
        if signal.get("side") != side:
            stale_fields.append("side")
        if signal_pattern is None or signal_pattern != expected_pattern:
            stale_fields.append("pattern")
        if (
            context.get("entry_signal_mode") is not None
            and EntryPatternPermittedGate.normalize(
                context.get("entry_signal_mode")
            ) != signal_pattern
        ):
            stale_fields.append("signal_mode")
        if signal_bar_id is None:
            stale_fields.append("signal_bar_missing")
        if expected_bar_id != signal_bar_id:
            stale_fields.append("dual_tf_bar")
        if confirmation_bar_id != signal_bar_id:
            stale_fields.append("confirmation_bar")
        if expected_wick_bar_id != signal_wick_bar_id:
            stale_fields.append("wick_bar")
        if (
            expected_confirmations is not None
            and signal.get("structure_confirmation") not in expected_confirmations
        ):
            stale_fields.append("signal_code")
        if stale_fields:
            logger.warning(
                "WILD_SWING_SIGNAL_STALE symbol=%s side=%s fields=%s "
                "signal_pattern=%s expected_pattern=%s confirmation=%s "
                "signal_bar=%s metadata_bar=%s confirmation_bar=%s",
                symbol, side, ",".join(stale_fields), signal_pattern,
                expected_pattern, signal.get("structure_confirmation"),
                signal_bar_id, expected_bar_id, confirmation_bar_id,
            )
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_SIGNAL_STALE_OR_INVALID")

        require_final_trend_alignment(
            fresh_frame,
            side,
            symbol,
            quote=tick_price,
            entry_confirmation=(
                "MA_CROSSOVER_WICK_FOLLOW_THROUGH"
                if context.get("wick_trigger_bar_id") is not None
                else signal.get("structure_confirmation")
            ),
        )

        from core.gates.macro_candle_structure_gate import MacroCandleStructureGate
        from core.services.candle_data import closed_entry_candles

        closed = closed_entry_candles(fresh_frame)
        if closed.empty:
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_NO_CLOSED_MARKET_DATA")
        if signal.get("is_intrabar") is True:
            current = fresh_frame.iloc[-1]
            if (
                bool(current.get("is_closed", True))
                or finite_bar_id(current.get("timestamp")) != signal_bar_id
            ):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_LIVE_CANDLE_IDENTITY_CHANGED"
                )
        else:
            current = closed.iloc[-1]
        required = (
            "open", "high", "low", "close", "kc_upper", "kc_lower",
            "kc_middle", "ma15", "atr",
        )
        if any(field not in current for field in required):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_MISSING")
        confirmation = str(signal.get("structure_confirmation") or "").upper()
        if confirmation in {
            INSTANT_BREAKOUT_INSIDE,
            CONFIRMED_2BAR_BREAKOUT,
            CONTINUATION_OUTSIDE_KC,
        }:
            try:
                entry_open = float(current["open"])
                entry_price = float(
                    tick_price if signal.get("is_intrabar") is True
                    else current["close"]
                )
                entry_upper = float(current["kc_upper"])
                entry_lower = float(current["kc_lower"])
                prior_atr = float(
                    closed.iloc[-1]["atr"]
                    if signal.get("is_intrabar") is True
                    else closed.iloc[-2]["atr"]
                )
            except (IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_QUALITY_DATA_INVALID"
                ) from exc
            if (
                not all(math.isfinite(value) and value > 0 for value in (
                    entry_open, entry_price, entry_upper, entry_lower, prior_atr,
                ))
                or entry_upper <= entry_lower
                or prior_atr <= 0
            ):
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_QUALITY_DATA_INVALID"
                )
            direction_body = (
                entry_price - entry_open
                if side == "LONG" else entry_open - entry_price
            )
            same_side_rail = entry_upper if side == "LONG" else entry_lower
            opposite_side_open = (
                entry_open < entry_lower
                if side == "LONG" else entry_open > entry_upper
            )
            rail_distance = (
                entry_price - same_side_rail
                if side == "LONG" else same_side_rail - entry_price
            )
            if opposite_side_open:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_OPPOSITE_RAIL_OPEN_BLOCK"
                )
            # 【極速破軌與兩根流優化】：
            # 1. 兩根流確認 (CONFIRMED_2BAR_BREAKOUT)：首根已破軌，次根同色延續 (direction_body > 0) 即授權進場
            # 2. 即時破軌 (INSTANT_BREAKOUT_INSIDE / INSTANT_BURST_BREAKOUT)：剛穿出軌道達 0.25 ATR 即可先發開倉，防止追高
            min_required_body = (
                0.0 if confirmation == CONFIRMED_2BAR_BREAKOUT
                else 0.25 * prior_atr
            )
            if direction_body <= min_required_body:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_BODY_BELOW_0_5_ATR"
                )
            if rail_distance < 0 or rail_distance > 3.0 * prior_atr:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_BREAKOUT_OUTSIDE_3_ATR_LIMIT"
                )
        try:
            macro_bar = {
                field: float(current[field])
                for field in ("open", "high", "low", "close")
            }
            macro_indicators = {
                field: float(current[field])
                for field in ("kc_upper", "kc_lower", "kc_middle", "ma15", "atr")
            }
            for field in (
                "ma5_current", "ma5_previous",
                "kc_middle_current", "kc_middle_previous",
            ):
                if field in signal:
                    macro_indicators[field] = float(signal[field])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_INVALID"
            ) from exc
        macro_values = tuple(macro_bar.values()) + tuple(macro_indicators.values())
        if (
            not all(math.isfinite(value) for value in macro_values)
            or macro_indicators["kc_upper"] <= macro_indicators["kc_lower"]
            or macro_indicators["atr"] <= 0
        ):
            raise ValueError("[FORBIDDEN_ENTRY] WILD_SWING_MACRO_DATA_INVALID")
        macro_entry_pattern = (
            "BREAKOUT"
            if confirmation in {
                INSTANT_BREAKOUT_INSIDE,
                INSTANT_BREAKOUT_OUTSIDE,
                CONFIRMED_2BAR_BREAKOUT,
                INSTANT_BURST_BREAKOUT,
                "MID_LINE_BREAKDOWN",
                "MID_LINE_BREAKOUT",
                "BREAKOUT",
                BREAK_STRONG,
                BREAK_CONFIRM,
                BREAK_CONFIRM_OPP,
                BREAK_STRONG_ADD,
                "BREAK_SINGLE",
            }
            else "CROSSOVER"
            if confirmation in {
                "MA_CROSSOVER", "MA_CROSSOVER_WICK_FOLLOW_THROUGH",
                "EMA_CROSS",
            }
            else "DIP_SNIPER"
            if confirmation in {"DIP_SNIPER", "PULLBACK"}
            else "CONTINUATION"
            if confirmation in {"CONTINUATION", "FIVE_LINE_CONTINUATION", "CONTINUATION_OUTSIDE_KC"}
            else signal_pattern
        )
        macro_allowed, macro_reason = MacroCandleStructureGate().can_open(
            side,
            macro_bar,
            macro_indicators,
            # The actual, freshly revalidated structural confirmation is the
            # source of truth if a legacy candidate label uses an alias.
            entry_pattern=macro_entry_pattern,
            structure_confirmation=signal.get("structure_confirmation"),
            structure_confirmed=signal.get("structure_confirmed") is True,
            channel_expanding=signal.get("channel_expanding") is True,
        )
        if not macro_allowed:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_MACRO_GATE: " + macro_reason
            )
        vision_mode = {
            INSTANT_BREAKOUT_INSIDE: "INSTANT_BREAK",
            CONFIRMED_2BAR_BREAKOUT: "NORMAL_BREAK",
            CONTINUATION_OUTSIDE_KC: "CONTINUATION",
            "MA_CROSSOVER": "MA_CROSS",
            "FIVE_LINE_CONTINUATION": "CONTINUATION",
            "MA5_MA15_1M_CROSS": "MA_CROSS",
            "INSTANT_BURST_BREAKOUT": "INSTANT_BREAK",
        }.get(confirmation, "CONTINUATION")
        if vision_mode is None:
            raise ValueError(
                "[FORBIDDEN_ENTRY] WILD_SWING_VISION_MODE_UNSUPPORTED"
            )
        enable_guard = (
            os.getenv("ENABLE_VISION_GUARD", "false").strip().lower()
            in ("true", "1", "yes")
        )
        if not enable_guard:
            logger.info(
                "WILD_SWING_PURE_MATH_FAST_PASS symbol=%s side=%s mode=%s (純量化毫秒級極速開倉)",
                symbol, side, vision_mode,
            )
        else:
            from core.vision.chart_guard import evaluate_breakout_vision

            vision_allowed, vision_reason = await evaluate_breakout_vision(
                fresh_frame, side, mode=vision_mode,
            )
            logger.info(
                "WILD_SWING_GEMINI_VISION symbol=%s side=%s mode=%s allowed=%s reason=%s",
                symbol, side, vision_mode, vision_allowed, vision_reason,
            )
            if not vision_allowed:
                raise ValueError(
                    "[FORBIDDEN_ENTRY] WILD_SWING_GEMINI_VETO: "
                    + str(vision_reason)
                )
        logger.info(
            "【GATE 通過: %s】symbol=%s side=%s bar=%s stage=final_firewall",
            signal_pattern, symbol, side, signal_bar_id,
        )
        logger.info(
            "WILD_SWING_PURE_MATH_FIREWALL_PASS symbol=%s side=%s confirmation=%s bar=%s",
            symbol, side, signal["structure_confirmation"], signal_bar_id,
        )
        return {
            "type": context.get("entry_signal_code"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_pattern": signal_pattern,
            "entry_signal_mode": signal_pattern,
            "entry_phase": "WILD_SWING_1M",
            "confirmation_bar_id": signal_bar_id,
            "close_price": float(signal.get("close") or fresh_frame.iloc[-1]["close"]),
            "price": float(signal.get("close") or fresh_frame.iloc[-1]["close"]),
        }

    code = context.get('entry_signal_code')
    is_pv_route = bool(context.get("is_pv_flip") or context.get("is_peak_valley_inflection"))
    if not is_pv_route and code not in ENTRY_CODES:
        from core.gates.pipeline import pipeline
        regime_problem = pipeline.market_regime_problem(symbol)
        if regime_problem:
            raise ValueError("[FORBIDDEN_ENTRY] " + regime_problem)
        raise ValueError('[FORBIDDEN_ENTRY] 缺少合法入口白名單訊號，禁止送單')
        
    # Retain identity checks, but a forming candle must be revalidated.
    snapshot = context.get('entry_snapshot')
    if snapshot:
        # Check snapshot identity
        if snapshot.get('symbol') != symbol:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong symbol')
        if snapshot.get('side') != side:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong side')
        if snapshot.get('signal_code') != code:
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong signal_code')
        if snapshot.get('signal_id') != context.get('signal_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong signal_id')
        if snapshot.get('candidate_bar_id') != context.get('candidate_bar_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong candidate_bar_id')
        if snapshot.get('closed_bar') != context.get('channel_confirmation_bar_id'):
            raise ValueError('[FORBIDDEN_ENTRY] ENTRY_FIREWALL_REJECT: wrong closed_bar_id')
            
        # Continue through fresh market validation; cached color is not permission.
        
    provider = getattr(account, 'entry_frame_provider', None)
    if not callable(provider):
        raise ValueError('[FORBIDDEN_ENTRY] 缺少可重驗的行情來源')
    try:
        frame = await provider(symbol)
    except Exception as exc:
        raise ValueError("[FORBIDDEN_ENTRY] 無法取得最新行情") from exc
        
    if frame is None or not frame.attrs.get('entry_finality_verified'):
        raise ValueError('[FORBIDDEN_ENTRY] 收線資料尚未通過獨立取樣確認')
    quote = float(frame.iloc[-1]['close'])
    if context.get("is_pv_flip"):
        from core.services.low_latency_exit import verify_pv_flip_entry_authority

        flip_quote = float(context.get("entry_gate_quote") or quote)
        if not verify_pv_flip_entry_authority(
            frame, side=side, live_price=flip_quote, context=context, symbol=symbol,
        ):
            raise ValueError("[FORBIDDEN_ENTRY] BLOCKED_PV_CONDITIONAL_FLIP_REVALIDATION")
        return {
            "type": str(context.get("entry_type") or f"PEAK_VALLEY_FLIP_{side}"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_phase": "PV_CONDITIONAL_FLIP",
            "price": flip_quote,
        }
    if context.get("is_peak_valley_inflection"):
        from core.services.low_latency_entry import evaluate_peak_valley_inflection_entry
        from core.services.low_latency_exit import unwrap_frame_ref
        from core.services.entry_contract import (
            opposite_side_close_cooldown_problem,
            same_bar_close_entry_problem,
            same_side_anti_churn_problem,
        )

        pv_quote = float(context.get("entry_gate_quote") or quote)
        frame_5m_raw = context.get("frame_5m")
        if frame_5m_raw is None and isinstance(getattr(frame, "attrs", None), dict):
            frame_5m_raw = frame.attrs.get("frame_5m")
        pv_5m = unwrap_frame_ref(frame_5m_raw)
        pv_reval = evaluate_peak_valley_inflection_entry(
            frame, live_price=pv_quote, symbol=symbol, df_5m=pv_5m, require_directional_candle=True,
        )
        if pv_reval.get("action") != f"OPEN_{side}" or pv_reval.get("is_consolidation"):
            raise ValueError(
                "[FORBIDDEN_ENTRY] BLOCKED_PEAK_VALLEY_REVALIDATION:"
                + str(pv_reval.get("consolidation_reason") or pv_reval.get("reason") or "HOLD")
            )
        churn_problem = same_side_anti_churn_problem(account, symbol, frame, side, pv_quote)
        if churn_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + churn_problem)
        same_bar_problem = same_bar_close_entry_problem(account, symbol, frame, side)
        if same_bar_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + same_bar_problem)
        opposite_cooldown_problem = opposite_side_close_cooldown_problem(account, symbol, frame, side)
        if opposite_cooldown_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + opposite_cooldown_problem)
        return {
            "type": str(context.get("entry_type") or f"PEAK_VALLEY_INFLECTION_{side}"),
            "side": side,
            "entry_mode": "WILD_SWING",
            "entry_phase": "PEAK_VALLEY_INFLECTION",
            "price": pv_quote,
        }
    is_peak_flip = code == 'AUTHORIZED_BY_PEAK_FLIP_SHORT' and side == 'SHORT'
    if is_peak_flip:
        # Rebuild the matched close plus fresh bearish-body authority at the
        # final order boundary. A valid reversal does not wait for KC/MA15 to
        # finish turning after price has already collapsed.
        from core.gates.pipeline import pipeline
        if pipeline.detect_peak_flip_short(frame, quote, account, symbol) is None:
            raise ValueError('[FORBIDDEN_ENTRY] BLOCKED_PEAK_FLIP_REVALIDATION')
    else:
        require_final_trend_alignment(
            frame,
            side,
            symbol,
            quote=quote,
            entry_confirmation=(
                "CONFIRMED_2BAR_BREAKOUT" if code in KC_PENDING_CODES else None
            ),
        )
    from core.services.entry_contract import (
        evaluate_death_cross_fast_lane,
        evaluate_golden_cross_fast_lane,
    )
    verified_fast_cross = (
        evaluate_golden_cross_fast_lane(frame, quote, symbol)
        if code == 'KC_GOLDEN_CROSS_FAST_LONG' and side == 'LONG'
        else evaluate_death_cross_fast_lane(frame, quote, symbol)
        if code == 'KC_DEATH_CROSS_FAST_SHORT' and side == 'SHORT'
        else None
    )
    from core.gates.pipeline import (
        DEATH_CROSS_FAST_SHORT_CODE, GOLDEN_CROSS_FAST_LONG_CODE,
        MOMENTUM_BURST_CODES, entry_strategy_type,
        fast_cross_evidence, fast_cross_ma15_slope_problem,
        is_meme_breakout_symbol, ma5_ma15_cross_chop_problem,
        strict_kc_entry_problem,
    )
    if code in (GOLDEN_CROSS_FAST_LONG_CODE, DEATH_CROSS_FAST_SHORT_CODE):
        slope_problem = fast_cross_ma15_slope_problem(
            frame, quote, side, symbol=symbol,
        )
        if slope_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + slope_problem)
        if fast_cross_evidence(frame, quote, side, symbol=symbol) is None:
            raise ValueError(
                '[FORBIDDEN_ENTRY] BLOCKED_FAST_CROSS_MA15_SLOPE_OR_EVIDENCE'
            )
    meme_golden_cross = (
        code == GOLDEN_CROSS_FAST_LONG_CODE and side == 'LONG'
        and is_meme_breakout_symbol(symbol)
    )
    cross_chop_problem = (
        None if meme_golden_cross or code in KC_PENDING_CODES
        or code in MEME_ENTRY_CODES
        or code in (
            'BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT',
            'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
            'KC_LIVE_PATTERN_BREAKOUT_LONG', 'KC_LIVE_PATTERN_BREAKOUT_SHORT',
            'KC_REALTIME_RAIL_BREACH_SHORT',
        ) else
        ma5_ma15_cross_chop_problem(
            frame, quote, symbol=symbol, log_result=True,
            side=side,
            allow_flat_ma15=code in (
                GOLDEN_CROSS_FAST_LONG_CODE,
                DEATH_CROSS_FAST_SHORT_CODE,
            ),
        )
    )
    if cross_chop_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + cross_chop_problem)
    breakout_codes = KC_PENDING_CODES | MEME_ENTRY_CODES | {
        'TRIGGER_A_KC_BREAKOUT', 'TRIGGER_C_CONTINUATION',
        'RE_ENTRY_LONG', 'RE_ENTRY_SHORT',
        'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
        'KC_LIVE_PATTERN_BREAKOUT_LONG', 'KC_LIVE_PATTERN_BREAKOUT_SHORT',
        'KC_REALTIME_RAIL_BREACH_SHORT',
    }
    kc_problem = strict_kc_entry_problem(
        frame, quote, side,
        strategy_type=(
            'BREAKOUT' if code in breakout_codes or is_peak_flip
            else entry_strategy_type(context.get('entry_phase'))
        ),
    )
    if kc_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + kc_problem)
    from core.services.entry_contract import (
        opposite_side_close_cooldown_problem, same_bar_close_entry_problem,
        same_side_anti_churn_problem,
    )
    meme_priority_channel = None
    from core.symbol_aliases import is_meme_breakout_symbol
    if is_meme_breakout_symbol(symbol):
        from core.gates.master_gate_funnel import MasterGateFunnel, market_snapshot_from_frame
        try:
            meme_priority_channel = MasterGateFunnel.priority_channel(
                market_snapshot_from_frame(frame, symbol, quote), side,
            )
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError, IndexError):
            meme_priority_channel = None
    # Meme death-cross/breakdown (and long mirrors) start a new wave: post-exit cooldowns are lifted.
    churn_problem = None if meme_priority_channel else same_side_anti_churn_problem(
        account, symbol, frame, side, quote,
    )
    if churn_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + churn_problem)
    same_bar_problem = (
        None if is_peak_flip
        else same_bar_close_entry_problem(account, symbol, frame, side)
    )
    if same_bar_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + same_bar_problem)
    opposite_cooldown_problem = (
        None if code in ('BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT') or is_peak_flip
        or meme_priority_channel
        else opposite_side_close_cooldown_problem(
            account, symbol, frame, side,
        )
    )
    if opposite_cooldown_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + opposite_cooldown_problem)
    from core.gates.pipeline import long_large_bearish_candle_problem
    if side == 'LONG':
        bearish_candle_problem = long_large_bearish_candle_problem(frame, quote)
        if bearish_candle_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + bearish_candle_problem)
    if (side == 'SHORT' and not is_peak_flip
            and code in (
                'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                'AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT',
                'AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT',
                'TOP_WATERFALL_FLIP',
                'AUTHORIZED_TOP_REVERSAL_SHORT',
                'CLIMAX_REVERSAL_FLIP',
            )
            and str(getattr(account, 'last_closed_side', {}).get(symbol, '')).upper() == 'LONG'):
        from core.services.strategies.outer_strategy import kc_bearish_midline_turn
        if not kc_bearish_midline_turn(frame, quote):
            raise ValueError(
                '[FORBIDDEN_ENTRY] BLOCKED_SHORT_FLIP_WITHOUT_BEARISH_KC_TURN'
            )
    from core.gates.pipeline import FLAT_LINE_BREAKOUT_TYPES, PIPELINE_ENTRY_TYPES, pipeline
    is_outer_rail_breakout = (
        code in FLAT_LINE_BREAKOUT_TYPES
        or pipeline.detect_realtime_breakout(frame, quote, side=side) is not None
    )
    midline_detector = (
        pipeline.detect_momentum_burst
        if code in MOMENTUM_BURST_CODES
        else pipeline.detect_midline_break_long if side == 'LONG'
        else pipeline.detect_midline_break_short
    )
    verified_midline_entry = midline_detector(
        frame, quote, side=side,
    )
    verified_midline_entry = bool(
        verified_midline_entry
        and verified_midline_entry.get('type') == code
        and verified_midline_entry.get('side') == side
    )
    is_flip_or_shadow = (
        code in ('AUTHORIZED_BY_TOP_WATERFALL_FLIP_SHORT', 'TOP_WATERFALL_FLIP',
                 'CLIMAX_REVERSAL_FLIP', 'AUTHORIZED_SHADOW_RETEST_ENTRY',
                 'SHADOW_RETEST_ENTRY',
                 'AUTHORIZED_BY_VALLEY_REVERSAL_FLIP_LONG',
                 'AUTHORIZED_BY_PEAK_FLIP_SHORT',
                 'AUTHORIZED_BY_PEAK_REVERSAL_FLIP_SHORT',
                 'AUTHORIZED_TOP_REVERSAL_SHORT')
        or code in (
            'BEARISH_INSTANT_BREAKOUT', 'BULLISH_INSTANT_BREAKOUT',
            'KC_LIVE_BODY_BREAKOUT_LONG', 'KC_LIVE_BODY_BREAKOUT_SHORT',
            'KC_REALTIME_RAIL_BREACH_SHORT',
        )
    )
    is_verified_live_breakout = (
        pipeline.has_strong_bullish_breakout(frame, quote) if side == 'LONG'
        else pipeline.has_strong_bearish_breakout(frame, quote)
    )
    is_exempt_from_regime = bool(
        code in KC_PENDING_CODES or is_flip_or_shadow
        or is_verified_live_breakout or verified_midline_entry
        or verified_fast_cross is not None
        or code in MEME_ENTRY_CODES
    )
    regime_problem = pipeline.market_regime_problem(symbol, frame, quote)
    if regime_problem and not is_exempt_from_regime:
        raise ValueError("[FORBIDDEN_ENTRY] " + regime_problem)
    if (code not in KC_PENDING_CODES and not is_flip_or_shadow and not verified_midline_entry
            and verified_fast_cross is None and code not in MEME_ENTRY_CODES):
        try:
            chop_problem = pipeline.chop_lockout_problem(
                frame, quote, allow_flat_lines=is_outer_rail_breakout,
                signal_code=code,
                allow_ma_tangle=verified_fast_cross is not None,
            )
        except TypeError:
            chop_problem = pipeline.chop_lockout_problem(frame, quote)
        if chop_problem:
            raise ValueError('[FORBIDDEN_ENTRY] ' + chop_problem)
    grace = context.get('pipeline_ttl_grace')
    # The two remaining entry authorities are always recomputed from the fresh
    # frame. A cached pipeline TTL decision must never bypass their contract.
    if grace is not None and code not in ENTRY_CODES:
        from core.gates.pipeline import PIPELINE_ENTRY_TYPES
        try:
            elapsed = time.monotonic() - float(grace['authorized_at_monotonic'])
            authorized_price = float(grace['authorized_price'])
            atr = float(grace['entry_atr'])
            quote_timestamp = float(grace['quote_timestamp'])
            quote = float(frame.iloc[-1]['close'])
            current_bar = float(frame.iloc[-1]['timestamp'])
            authorized_decision = grace['decision']
            stamp = float(authorized_decision['confirmation_bar_id'])
            adverse_move = (
                max(0.0, authorized_price - quote)
                if side == 'LONG'
                else max(0.0, quote - authorized_price)
            )
            quote_age = time.time() - quote_timestamp
            if (
                elapsed > 3
                and code in PIPELINE_ENTRY_TYPES
                and isinstance(authorized_decision, dict)
                and authorized_decision.get('_is_authorized')
                and authorized_decision.get('type') == code
                and authorized_decision.get('side') == side
                and authorized_decision.get('pending_signal_id') == grace.get('pending_signal_id')
                and grace.get('pending_signal_id') == context.get('signal_id')
                and current_bar == stamp
                and all(math.isfinite(value) for value in (
                    authorized_price, atr, quote, current_bar, stamp,
                    quote_age, adverse_move,
                ))
                and authorized_price > 0
                and atr > 0
                and quote > 0
                and 0 <= quote_age <= 30
                and adverse_move / atr <= 0.8
            ):
                from core.gates.pipeline import pipeline
                refreshed_at = time.monotonic()
                refreshed = pipeline.authorize(
                    authorized_decision, frame, quote, symbol=symbol,
                    requested_side=side,
                )
                if (
                    refreshed is not None
                    and refreshed.get('_is_authorized')
                    and refreshed.get('type') == code
                    and refreshed.get('side') == side
                    and refreshed.get('pending_signal_id') == grace.get('pending_signal_id')
                    and refreshed.get('confirmation_bar_id') == stamp
                ):
                    authorized_decision = refreshed
                    authorized_price = quote
                    atr = float(refreshed['entry_atr'])
                    stamp = float(refreshed['confirmation_bar_id'])
                    elapsed = time.monotonic() - refreshed_at
                    adverse_move = 0.0
                    import logging
                    logging.getLogger('uvicorn.error').info(
                        '[ENTRY_FIREWALL] Refreshed same-bar pipeline authorization '
                        f'for {symbol} {side}: {code}'
                    )
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
            raise ValueError('[FORBIDDEN_ENTRY] TTL grace evidence is invalid')
        failures = []
        if code not in PIPELINE_ENTRY_TYPES:
            failures.append('UNSUPPORTED_ENTRY_TYPE')
        if (
            not isinstance(authorized_decision, dict)
            or not authorized_decision.get('_is_authorized')
            or authorized_decision.get('type') != code
            or authorized_decision.get('side') != side
        ):
            failures.append('AUTHORIZATION_MISMATCH')
        if (
            not isinstance(authorized_decision, dict)
            or authorized_decision.get('pending_signal_id') != grace.get('pending_signal_id')
            or grace.get('pending_signal_id') != context.get('signal_id')
        ):
            failures.append('SIGNAL_ID_MISMATCH')
        values = (
            elapsed, authorized_price, atr, quote_timestamp, quote,
            current_bar, stamp, quote_age, adverse_move,
        )
        if not all(math.isfinite(value) for value in values):
            failures.append('NONFINITE_EVIDENCE')
        if not math.isfinite(elapsed) or not 0 <= elapsed <= 3:
            failures.append('AUTHORIZATION_TTL_EXPIRED')
        if not math.isfinite(authorized_price) or authorized_price <= 0:
            failures.append('INVALID_AUTHORIZED_PRICE')
        if not math.isfinite(atr) or atr <= 0:
            failures.append('INVALID_ATR')
        if not math.isfinite(quote) or quote <= 0:
            failures.append('INVALID_QUOTE')
        if not math.isfinite(current_bar) or current_bar <= 0:
            failures.append('INVALID_CURRENT_BAR')
        if not math.isfinite(quote_age) or not 0 <= quote_age <= 30:
            failures.append('STALE_QUOTE')
        adverse_atr = adverse_move / atr if math.isfinite(atr) and atr > 0 else math.inf
        if not math.isfinite(adverse_atr) or adverse_atr > 0.8:
            failures.append('ADVERSE_SLIPPAGE_LIMIT')
        if failures:
            metrics = (
                f'elapsed_seconds={elapsed:.3f} quote_age_seconds={quote_age:.3f} '
                f'adverse_slippage_atr={adverse_atr:.3f} current_bar={current_bar} '
                f'authorized_bar={stamp}'
            )
            raise ValueError(
                '[FORBIDDEN_ENTRY] TTL grace rejected: '
                + ','.join(dict.fromkeys(failures))
                + f'; {metrics}'
            )
        decision = dict(authorized_decision)
        decision['price'] = quote
        decision['close_price'] = quote
    else:
        diagnostics = {}
        decision = evaluate_entry_contract(frame, code=code, account=account, symbol=symbol, diagnostics=diagnostics)
        if decision is None or decision['side'] != side:
            raise ValueError('[FORBIDDEN_ENTRY] 冷卻或最新入口行情不符: ' + diagnostics['reason'])
    from core.gates.pipeline import (
        STRATEGY_TYPE_BREAKOUT,
        entry_strategy_type,
    )
    is_breakout = (
        entry_strategy_type(decision.get("entry_phase"))
        == STRATEGY_TYPE_BREAKOUT
    )
    require_macro_candle_structure(
        frame,
        side,
        float(decision.get("price", frame.iloc[-1]["close"])),
        symbol,
        entry_pattern="BREAKOUT" if is_breakout else "CONTINUATION",
        structure_confirmation="KC_OUTER_BREAKOUT" if is_breakout else None,
        channel_expanding=is_breakout,
    )
    from core.gates.pipeline import entry_market_structure_problem
    market_structure_problem = entry_market_structure_problem(
        frame, float(frame.iloc[-1]['close']), side,
        entry_phase=decision.get('entry_phase'), symbol=symbol,
    )
    if market_structure_problem:
        raise ValueError('[FORBIDDEN_ENTRY] ' + market_structure_problem)
    expected_id = snapshot.get('pending_signal_id') if snapshot else None
    if expected_id is not None and expected_id != decision.get('pending_signal_id'):
        raise ValueError('[FORBIDDEN_ENTRY] 原始突破訊號已改變')
    stamp = float(decision['confirmation_bar_id'])
    if grace is None:
        age = time.time() * 1000 - (stamp if decision.get('intrabar') else stamp + 60000)
        if not math.isfinite(age) or not 0 <= age <= (60000 if decision.get('intrabar') else 90000):
            raise ValueError('[FORBIDDEN_ENTRY] 已收線訊號過期或來自未來')
    else:
        decision['intrabar'] = True
    if context.get('channel_confirmation_bar_id') != stamp:
        raise ValueError('[FORBIDDEN_ENTRY] 下單確認 K 已改變')
    from core.services.candle_data import entry_frame_evidence
    if snapshot:
        snapshot.update(signal_code=decision['type'], closed_bar=stamp,
                        quote_price=decision['price'],
                        closed_price=decision['close_price'],
                        entry_phase=decision['entry_phase'],
                        breakout_bar_id=decision['breakout_bar_id'],
                        pair_confirmation_bar_id=decision['pair_confirmation_bar_id'],
                        finality_server_ms=frame.attrs.get('entry_finality_server_ms'),
                        evidence=entry_frame_evidence(frame))
        snapshot.update({key: decision[key] for key in ENTRY_EVIDENCE_KEYS if key in decision})
    return decision


# ===========================================================================
# 龙虾/USDT 多空雙向鏡像對稱最高防火牆（含中文診斷標籤）
# ===========================================================================
LOBSTER_FIREWALL_MAX_ENTRIES_15M = 2
LOBSTER_FIREWALL_CONSECUTIVE_SL_LIMIT = 2
LOBSTER_FIREWALL_CONSECUTIVE_SL_COOLDOWN_BARS = 10
LOBSTER_FIREWALL_SAME_SIDE_COOLDOWN_BARS = 2
LOBSTER_FIREWALL_MIN_KC_ROOM_FEE_MULT = 1.8

LOBSTER_FIREWALL_ZH_LABELS: dict[str, str] = {
    "BLOCKED_LOBSTER_MA_ADHESION": "均線黏合攔截",
    "BLOCKED_LOBSTER_LONG_MA1_MA3_NOT_ABOVE_MID": "MA1/3未站上中軌禁多",
    "BLOCKED_LOBSTER_SHORT_MA1_MA3_NOT_BELOW_MID": "MA1/3未跌破中軌禁空",
    "BLOCKED_LOBSTER_LONG_MA1_MA3_SLOPE_DOWN": "MA1/3向下禁多",
    "BLOCKED_LOBSTER_SHORT_MA1_MA3_SLOPE_UP": "MA1/3向上禁空",
    "BLOCKED_LOBSTER_5M_EMA_STEEP_DOWN_LONG": "5M中軌仍向下壓制禁多",
    "BLOCKED_LOBSTER_5M_EMA_STEEP_UP_SHORT": "5M中軌仍向上支撐禁空",
    "BLOCKED_LOBSTER_LONG_NOT_ABOVE_MID": "未站穩中軌攔截",
    "BLOCKED_LOBSTER_LONG_NO_BULL_CANDLE": "未收止跌陽線",
    "BLOCKED_LOBSTER_LONG_UPPER_WICK_CHASE": "長上影防追高",
    "BLOCKED_LOBSTER_SHORT_COUNTER_TREND_BULL": "逆勢多頭攔截",
    "BLOCKED_LOBSTER_SHORT_1M_MID_UP": "1M中軌向上禁空",
    "BLOCKED_LOBSTER_LONG_1M_MID_DOWN": "1M中軌向下禁多",
    "BLOCKED_LOBSTER_SHORT_3M_UP_FORBIDDEN": "3M結構向上禁空",
    "BLOCKED_LOBSTER_LONG_3M_DOWN_FORBIDDEN": "3M結構向下禁多",
    "BLOCKED_LOBSTER_SHORT_NOT_BELOW_MID": "未跌破中軌攔截",
    "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE": "未收轉弱陰線",
    "BLOCKED_LOBSTER_SHORT_LOWER_WICK_CHASE": "長下影防追空",
    "BLOCKED_LOBSTER_KC_ROOM_TOO_NARROW": "通道空間不足1.8倍手續費",
    "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_1_8X": "通道空間不足1.8倍手續費",
    "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK": "防重複開倉鎖定",
    "BLOCKED_LOBSTER_FREQUENCY_CIRCUIT_BREAKER": "頻繁交易熔斷",
    "BLOCKED_LOBSTER_SAME_SIDE_COOLDOWN": "平倉冷卻中",
    "BLOCKED_LOBSTER_WAIT_DATA_RECOVERY_BAR": "斷線恢復穩定中",
    "BLOCKED_SMART_FLIP_HIGH_BIAS_LONG": "高乖離防追多",
    "BLOCKED_SMART_FLIP_HIGH_BIAS_SHORT": "高乖離防追空",
    "BLOCKED_WHIPSAW_GLOBAL_COOLDOWN": "連環雙巴熔斷冷卻",
    "BLOCKED_HARD_STOP_COOLDOWN": "止損冷卻觀察中",
    "BLOCKED_DEAD_FISH_NARROW_CHANNEL": "死魚窄通道禁開",
    "BLOCKED_INTRABAR_WINDOW_EXPIRED": "非收線前10秒禁開",
}


def lobster_firewall_zh_label(reason_code: str) -> str:
    return LOBSTER_FIREWALL_ZH_LABELS.get(str(reason_code or ""), str(reason_code or ""))


def evaluate_lobster_short_market_rules(
    closed_1m,
    closed_3m,
    quote_val: float,
    *,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, dict]:
    """Symmetric SHORT firewall mirroring LONG rules + A-turn 3M breakdown fast track."""
    if closed_1m is None or len(closed_1m) < 6:
        return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", {"reason": "INSUFFICIENT_1M"}
    row = closed_1m.iloc[-1]
    prev = closed_1m.iloc[-2]
    c_open = float(row["open"])
    c_close = float(row["close"])
    c_high = float(row["high"])
    c_low = float(row["low"])
    c_mid = float(row["kc_middle"])
    c_lower = float(row["kc_lower"])
    c_atr = float(row["atr"])
    prev_mid = float(prev["kc_middle"])
    prev_open = float(prev["open"])
    prev_close = float(prev["close"])

    if not all(math.isfinite(v) for v in (c_open, c_close, c_high, c_low, c_mid, c_lower, c_atr, prev_mid, quote_val)) or c_atr <= 0 or quote_val <= 0:
        return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", {"reason": "INVALID_NUMERIC"}

    # 3. 轉弱陰線與實體 50% 防護（嚴禁上影線摸頂）
    if not (c_close < c_open):
        return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", {"close": c_close, "open": c_open}
    body = abs(c_open - c_close)
    body_mid = c_close + 0.5 * body
    if quote_val > body_mid:
        return False, "BLOCKED_LOBSTER_SHORT_NO_BEAR_CANDLE", {"quote": quote_val, "body_mid": body_mid}

    # 3M 結構檢查
    mid_3m_up = False
    broke_3m_mid = False
    mid_3m_turning_down = False
    if closed_3m is not None and len(closed_3m) >= 2:
        m3_curr = float(closed_3m.iloc[-1]["kc_middle"])
        m3_prev = float(closed_3m.iloc[-2]["kc_middle"])
        mid_3m_up = m3_curr > m3_prev
        mid_3m_turning_down = m3_curr < m3_prev
        broke_3m_mid = c_close < m3_curr and c_open > m3_curr

    # 防地板追空：下影線不得大於實體 1.5 倍（實體飽滿有效跌破 3M 中軌且 3M 拐頭向下豁免）
    lower_wick = max(0.0, c_close - c_low)
    if lower_wick > LOBSTER_LONG_MAX_UPPER_WICK_BODY_RATIO * max(body, 1e-12):
        if not (broke_3m_mid and mid_3m_turning_down):
            return False, "BLOCKED_LOBSTER_SHORT_LOWER_WICK_CHASE", {"lower_wick": lower_wick, "body": body}

    # 4. 通道空間 > 1.8 倍雙邊手續費（原始價格百分比不乘槓桿，雙重價格基準：已收線收盤價 + 即時市價）
    round_trip_fee_dist = quote_val * (2.0 * max(float(fee_rate), 0.0002))
    min_room = LOBSTER_FIREWALL_MIN_KC_ROOM_FEE_MULT * round_trip_fee_dist
    room_quote = max(0.0, quote_val - c_lower)
    room_close = max(0.0, c_close - c_lower)
    if room_quote <= min_room or room_close <= min_room:
        return False, "BLOCKED_LOBSTER_KC_ROOM_BELOW_FEE_1_8X", {"room_quote": room_quote, "room_close": room_close, "min_room": min_room}

    # 1. MA1 + MA3 雙線過軌＋雙線斜率鐵律（放寬 MA5，MA1 < MA3 且雙線皆向下且跌破 1M KC 中軌）
    closes_1m = closed_1m["close"].astype(float)
    ma1 = float(closes_1m.iloc[-1])
    ma1_prev = float(closes_1m.iloc[-2])
    ma3_series = closes_1m.rolling(3).mean()
    ma3 = float(ma3_series.iloc[-1])
    ma3_prev = float(ma3_series.iloc[-2])
    ma5_curr = float(closes_1m.rolling(5).mean().iloc[-1])
    ma5_prev = float(closes_1m.rolling(5).mean().iloc[-2]) if len(closes_1m) >= 6 else ma5_curr
    min_gap = max(LOBSTER_LONG_MIN_MA_GAP_ATR * c_atr, LOBSTER_LONG_MIN_MA_GAP_PCT * quote_val)
    if ma1 >= ma3:
        return False, "BLOCKED_LOBSTER_SHORT_COUNTER_TREND_BULL", {"ma1": ma1, "ma3": ma3}
    if not (ma1 < ma1_prev and ma3 < ma3_prev):
        return False, "BLOCKED_LOBSTER_SHORT_MA1_MA3_SLOPE_UP", {"ma1": ma1, "ma1_prev": ma1_prev, "ma3": ma3, "ma3_prev": ma3_prev}
    if not (ma1 < c_mid and ma3 < c_mid):
        return False, "BLOCKED_LOBSTER_SHORT_MA1_MA3_NOT_BELOW_MID", {"ma1": ma1, "ma3": ma3, "c_mid": c_mid}
    if (ma3 - ma1) < min_gap:
        return False, "BLOCKED_LOBSTER_MA_ADHESION", {"ma_gap": ma3 - ma1, "min_gap": min_gap}
    # MA5 僅作輔助：不可陡峭向上支撐
    if (ma5_curr - ma5_prev) > 0.35 * c_atr:
        return False, "BLOCKED_LOBSTER_SHORT_COUNTER_TREND_BULL", {"ma5_slope": ma5_curr - ma5_prev}

    # 1M KC 中軌必須明確向下（向上或走平一律無條件禁空）
    if not (c_mid < prev_mid):
        return False, "BLOCKED_LOBSTER_SHORT_1M_MID_UP", {"c_mid": c_mid, "prev_mid": prev_mid}
    # 3M 結構向上禁空（唯一例外 A 轉破位快速通道：破 3M 中軌 + 1M 中軌向下 + MA1/MA3 死叉雙向下 + 連2陰線）
    two_bear_bars = (c_close < c_open) and (prev_close < prev_open)
    a_turn_fast_track = bool(broke_3m_mid and (c_mid < prev_mid) and (ma1 < ma3) and (ma1 < ma1_prev and ma3 < ma3_prev) and two_bear_bars)
    if mid_3m_up and not a_turn_fast_track:
        return False, "BLOCKED_LOBSTER_SHORT_3M_UP_FORBIDDEN", {"mid_3m_up": True}

    return True, "PERMIT_LOBSTER_SHORT_FIREWALL", {"a_turn_fast_track": a_turn_fast_track}


def evaluate_lobster_symmetric_firewall(
    side: str,
    closed_1m,
    closed_3m,
    quote_val: float,
    *,
    closed_5m=None,
    has_active_position: bool = False,
    open_orders_count: int = 0,
    current_1m_bar_ms: int = 0,
    last_entry_1m_bar_ms: int = 0,
    recent_entry_timestamps_ms: list[int] | None = None,
    consecutive_sl_count: int = 0,
    bars_since_last_exit: int = 999,
    last_closed_side: str = "",
    last_exit_price: float = 0.0,
    crossed_mid_after_exit: bool = False,
    recovered_from_data_suspended_bars: int = 999,
    now_ms: int | None = None,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, str, dict]:
    """Master symmetric LONG/SHORT firewall for 龙虾/USDT.

    Returns (allowed, reason_code, zh_label, details).
    """
    side_u = str(side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK", "防重複開倉鎖定", {"side": side}

    # 1. 防重複開倉鎖：無持倉、無未成交委託單、同根 1M K 線最多一次
    if has_active_position or int(open_orders_count or 0) > 0:
        code = "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK"
        return False, code, lobster_firewall_zh_label(code), {"open_orders": open_orders_count}
    if current_1m_bar_ms > 0 and last_entry_1m_bar_ms == current_1m_bar_ms:
        code = "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK"
        return False, code, lobster_firewall_zh_label(code), {"same_bar_ms": current_1m_bar_ms}

    # 2. WAIT_DATA_SUSPENDED 恢復後須等 1 根完整收線
    if recovered_from_data_suspended_bars < 1:
        code = "BLOCKED_LOBSTER_WAIT_DATA_RECOVERY_BAR"
        return False, code, lobster_firewall_zh_label(code), {}

    # 3. 頻率熔斷：15 分鐘內最多 2 次開倉；連續 2 次止損後 10 根 1M 全局冷卻
    now_val = int(now_ms if now_ms is not None else time.time() * 1000)
    recent_15m = [t for t in (recent_entry_timestamps_ms or []) if (now_val - int(t)) <= 15 * 60 * 1000]
    if len(recent_15m) >= LOBSTER_FIREWALL_MAX_ENTRIES_15M:
        code = "BLOCKED_LOBSTER_FREQUENCY_CIRCUIT_BREAKER"
        return False, code, lobster_firewall_zh_label(code), {"entries_15m": len(recent_15m)}
    if consecutive_sl_count >= LOBSTER_FIREWALL_CONSECUTIVE_SL_LIMIT and bars_since_last_exit < LOBSTER_FIREWALL_CONSECUTIVE_SL_COOLDOWN_BARS:
        code = "BLOCKED_LOBSTER_FREQUENCY_CIRCUIT_BREAKER"
        return False, code, lobster_firewall_zh_label(code), {"consecutive_sl": consecutive_sl_count}

    # 4. 同向冷卻 2 根 1M（異向反手不受限制）
    last_side_u = str(last_closed_side or "").upper()
    is_same_side = bool(last_side_u and last_side_u == side_u)
    if is_same_side and bars_since_last_exit < LOBSTER_FIREWALL_SAME_SIDE_COOLDOWN_BARS:
        code = "BLOCKED_LOBSTER_SAME_SIDE_COOLDOWN"
        return False, code, lobster_firewall_zh_label(code), {"bars_since_exit": bars_since_last_exit}

    # 5. 平倉後雙路徑重置（僅同向重入套用；首單或異向反手免除）
    if is_same_side and closed_1m is not None and len(closed_1m) >= 1:
        c_close = float(closed_1m.iloc[-1]["close"])
        c_open = float(closed_1m.iloc[-1]["open"])
        c_mid = float(closed_1m.iloc[-1]["kc_middle"])
        c_atr = float(closed_1m.iloc[-1]["atr"])
        if side_u == "LONG":
            if crossed_mid_after_exit:
                if c_close <= c_mid:
                    code = "BLOCKED_LOBSTER_LONG_NOT_ABOVE_MID"
                    return False, code, lobster_firewall_zh_label(code), {"close": c_close, "mid": c_mid}
            else:
                near_mid_bull = (abs(float(closed_1m.iloc[-1]["low"]) - c_mid) <= LOBSTER_LONG_PATH_B_NEAR_MID_ATR * c_atr) and (c_close > c_open)
                broke_exit = last_exit_price > 0 and quote_val > last_exit_price
                if not (near_mid_bull or broke_exit):
                    code = "BLOCKED_LOBSTER_LONG_NOT_ABOVE_MID"
                    return False, code, lobster_firewall_zh_label(code), {"path": "B_LONG"}
        else:
            if crossed_mid_after_exit:
                if c_close >= c_mid:
                    code = "BLOCKED_LOBSTER_SHORT_NOT_BELOW_MID"
                    return False, code, lobster_firewall_zh_label(code), {"close": c_close, "mid": c_mid}
            else:
                near_mid_bear = (abs(float(closed_1m.iloc[-1]["high"]) - c_mid) <= LOBSTER_LONG_PATH_B_NEAR_MID_ATR * c_atr) and (c_close < c_open)
                broke_exit = last_exit_price > 0 and quote_val < last_exit_price
                if not (near_mid_bear or broke_exit):
                    code = "BLOCKED_LOBSTER_SHORT_NOT_BELOW_MID"
                    return False, code, lobster_firewall_zh_label(code), {"path": "B_SHORT"}

    # 5.5. 5M EMA 斜率方向確認（廢除 5M EMA 與 1M/3M 中軌高低位置比較，僅看斜率）
    if closed_5m is not None and len(closed_5m) >= 2:
        col_5m = "ema7" if "ema7" in closed_5m.columns else ("kc_middle" if "kc_middle" in closed_5m.columns else "close")
        ema5_curr = float(closed_5m[col_5m].iloc[-1])
        ema5_prev = float(closed_5m[col_5m].iloc[-2])
        if math.isfinite(ema5_curr) and math.isfinite(ema5_prev) and ema5_prev > 0:
            steep_pct = 0.0005  # 0.05% 陡峭斜率門檻
            if side_u == "LONG" and (ema5_prev - ema5_curr) / ema5_prev > steep_pct:
                code = "BLOCKED_LOBSTER_5M_EMA_STEEP_DOWN_LONG"
                return False, code, lobster_firewall_zh_label(code), {"ema5_curr": ema5_curr, "ema5_prev": ema5_prev}
            if side_u == "SHORT" and (ema5_curr - ema5_prev) / ema5_prev > steep_pct:
                code = "BLOCKED_LOBSTER_5M_EMA_STEEP_UP_SHORT"
                return False, code, lobster_firewall_zh_label(code), {"ema5_curr": ema5_curr, "ema5_prev": ema5_prev}

    # 6. 多空市場結構濾網
    if side_u == "LONG":
        # 提早進場規則：放寬 MA5，改以已收線 MA1 > MA3、雙線斜率皆向上且站上 1M KC 中軌之上
        if closed_1m is not None and len(closed_1m) >= 5:
            _closes = closed_1m["close"].astype(float)
            _ma1 = float(_closes.iloc[-1])
            _ma1_prev = float(_closes.iloc[-2])
            _ma3_s = _closes.rolling(3).mean()
            _ma3 = float(_ma3_s.iloc[-1])
            _ma3_prev = float(_ma3_s.iloc[-2])
            _mid = float(closed_1m["kc_middle"].iloc[-1])
            _mid_prev = float(closed_1m["kc_middle"].iloc[-2])
            _atr = float(closed_1m["atr"].iloc[-1])
            _ma5_curr = float(_closes.rolling(5).mean().iloc[-1])
            _ma5_prev = float(_closes.rolling(5).mean().iloc[-2]) if len(_closes) >= 6 else _ma5_curr
            _min_gap = max(LOBSTER_LONG_MIN_MA_GAP_ATR * _atr, LOBSTER_LONG_MIN_MA_GAP_PCT * quote_val)
            # 1M KC 中軌必須明確向上（向下或走平一律無條件禁多）
            if not (_mid > _mid_prev):
                code = "BLOCKED_LOBSTER_LONG_1M_MID_DOWN"
                return False, code, lobster_firewall_zh_label(code), {"c_mid": _mid, "prev_mid": _mid_prev}
            if not (_ma1 > _ma1_prev and _ma3 > _ma3_prev):
                code = "BLOCKED_LOBSTER_LONG_MA1_MA3_SLOPE_DOWN"
                return False, code, lobster_firewall_zh_label(code), {"ma1": _ma1, "ma1_prev": _ma1_prev, "ma3": _ma3, "ma3_prev": _ma3_prev}
            if not (_ma1 > _ma3 and _ma1 > _mid and _ma3 > _mid):
                code = "BLOCKED_LOBSTER_LONG_MA1_MA3_NOT_ABOVE_MID"
                return False, code, lobster_firewall_zh_label(code), {"ma1": _ma1, "ma3": _ma3, "mid": _mid}
            # 3M 結構向下禁多（唯一例外 V 轉突破快速通道：站上 3M 中軌 + 1M 中軌向上 + MA1/MA3 金叉雙向上 + 連2陽線）
            if closed_3m is not None and len(closed_3m) >= 2:
                _m3_curr = float(closed_3m["kc_middle"].iloc[-1])
                _m3_prev = float(closed_3m["kc_middle"].iloc[-2])
                if _m3_curr < _m3_prev:
                    _c_open = float(closed_1m["open"].iloc[-1])
                    _p_open = float(closed_1m["open"].iloc[-2])
                    _p_close = float(closed_1m["close"].iloc[-2])
                    _two_bull = (_ma1 > _c_open) and (_p_close > _p_open)
                    _v_turn = (_ma1 > _m3_curr) and (_c_open < _m3_curr) and _two_bull
                    if not _v_turn:
                        code = "BLOCKED_LOBSTER_LONG_3M_DOWN_FORBIDDEN"
                        return False, code, lobster_firewall_zh_label(code), {"m3_curr": _m3_curr, "m3_prev": _m3_prev}
            if (_ma1 - _ma3) < _min_gap:
                code = "BLOCKED_LOBSTER_MA_ADHESION"
                return False, code, lobster_firewall_zh_label(code), {"ma_gap": _ma1 - _ma3, "min_gap": _min_gap}
            if (_ma5_prev - _ma5_curr) > 0.35 * _atr:
                code = "BLOCKED_LOBSTER_MA_ADHESION"
                return False, code, lobster_firewall_zh_label(code), {"ma5_steep_down": _ma5_prev - _ma5_curr}
        ok, code, det = evaluate_lobster_long_market_rules(
            closed_1m, quote_val, frame_3m=closed_3m, taker_fee_rate=fee_rate,
        )
        if not ok:
            mapped = {
                "BLOCKED_LOBSTER_LONG_MA_ADHESION_CHOP": "BLOCKED_LOBSTER_MA_ADHESION",
                "BLOCKED_LOBSTER_LONG_MA_TANGLE_CHOP": "BLOCKED_LOBSTER_MA_ADHESION",
                "BLOCKED_LOBSTER_LONG_PREV_1M_NOT_BULLISH": "BLOCKED_LOBSTER_LONG_NO_BULL_CANDLE",
                "BLOCKED_LOBSTER_LONG_PRICE_BELOW_BULL_BODY_50PCT": "BLOCKED_LOBSTER_LONG_NO_BULL_CANDLE",
                "BLOCKED_LOBSTER_LONG_UPPER_WICK_TOO_LONG": "BLOCKED_LOBSTER_LONG_UPPER_WICK_CHASE",
                "BLOCKED_LOBSTER_LONG_KC_ROOM_BELOW_FEE_2_5X": "BLOCKED_LOBSTER_KC_ROOM_TOO_NARROW",
            }.get(code, code)
            return False, mapped, lobster_firewall_zh_label(mapped), det
        return True, "PERMIT_LOBSTER_LONG_FIREWALL", "放行", det
    else:
        ok, code, det = evaluate_lobster_short_market_rules(
            closed_1m, closed_3m, quote_val, fee_rate=fee_rate,
        )
        if not ok:
            return False, code, lobster_firewall_zh_label(code), det
        return True, "PERMIT_LOBSTER_SHORT_FIREWALL", "放行", det


# ===========================================================================
# 第二層：穿軌熔斷後的「聰明反手」與「防雙巴 / 防接盤」評估（多空對稱）
# ===========================================================================
LOBSTER_SMART_FLIP_MAX_BIAS_WIDTH_MULT = 1.5
LOBSTER_WHIPSAW_COOLDOWN_BARS = 5
LOBSTER_HARD_STOP_COOLDOWN_BARS = 3


def evaluate_lobster_smart_flip(
    target_side: str,
    exit_reason: str,
    closed_1m,
    closed_3m,
    current_price: float,
    *,
    current_1m_bar_ms: int = 0,
    last_flip_1m_bar_ms: int = 0,
    whipsaw_cooldown_remaining_bars: int = 0,
    bars_since_hard_stop: int = 999,
) -> tuple[bool, str, str, dict]:
    """Evaluate symmetric smart flip immediately after band-breach emergency exit."""
    side_u = str(target_side or "").upper()
    if side_u not in {"LONG", "SHORT"}:
        return False, "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK", "防重複開倉鎖定", {}

    # 連環雙巴全局 5 根冷卻
    if whipsaw_cooldown_remaining_bars > 0:
        code = "BLOCKED_WHIPSAW_GLOBAL_COOLDOWN"
        return False, code, lobster_firewall_zh_label(code), {"remaining_bars": whipsaw_cooldown_remaining_bars}

    # 非穿軌硬止損強制 3 根 1M 冷卻
    reason_u = str(exit_reason or "").upper()
    if "HARD_STOP" in reason_u and bars_since_hard_stop < LOBSTER_HARD_STOP_COOLDOWN_BARS:
        code = "BLOCKED_HARD_STOP_COOLDOWN"
        return False, code, lobster_firewall_zh_label(code), {"bars_since_hard_stop": bars_since_hard_stop}

    # 同一根 1M K 線最多執行一次緊急平倉+反手
    if current_1m_bar_ms > 0 and last_flip_1m_bar_ms == current_1m_bar_ms:
        code = "BLOCKED_LOBSTER_DUPLICATE_ENTRY_LOCK"
        return False, code, lobster_firewall_zh_label(code), {"same_flip_bar_ms": current_1m_bar_ms}

    if closed_1m is None or len(closed_1m) < 2:
        code = "BLOCKED_LOBSTER_WAIT_DATA_RECOVERY_BAR"
        return False, code, lobster_firewall_zh_label(code), {}

    row = closed_1m.iloc[-1]
    mid_1m = float(row["kc_middle"])
    upper_1m = float(row["kc_upper"])
    lower_1m = float(row["kc_lower"])
    kc_width = max(upper_1m - lower_1m, 1e-12)

    # 乖離率防追價：遠離 1M KC 中軌超過 1.5 倍通道寬度即攔截
    bias_dist = (current_price - mid_1m) if side_u == "LONG" else (mid_1m - current_price)
    if bias_dist > LOBSTER_SMART_FLIP_MAX_BIAS_WIDTH_MULT * kc_width:
        code = "BLOCKED_SMART_FLIP_HIGH_BIAS_LONG" if side_u == "LONG" else "BLOCKED_SMART_FLIP_HIGH_BIAS_SHORT"
        return False, code, lobster_firewall_zh_label(code), {"bias_dist": bias_dist, "kc_width": kc_width}

    # 確認 1M/3M 中軌與均線同向轉強/轉弱
    prev_mid_1m = float(closed_1m.iloc[-2]["kc_middle"])
    m1_aligned = (mid_1m >= prev_mid_1m) if side_u == "LONG" else (mid_1m <= prev_mid_1m)
    m3_aligned = True
    if closed_3m is not None and len(closed_3m) >= 2:
        m3_curr = float(closed_3m.iloc[-1]["kc_middle"])
        m3_prev = float(closed_3m.iloc[-2]["kc_middle"])
        m3_aligned = (m3_curr >= m3_prev) if side_u == "LONG" else (m3_curr <= m3_prev)
    if not (m1_aligned and m3_aligned):
        code = "BLOCKED_LOBSTER_MA_ADHESION"
        return False, code, lobster_firewall_zh_label(code), {"m1_aligned": m1_aligned, "m3_aligned": m3_aligned}

    return True, f"PERMIT_SMART_FLIP_{side_u}", "允許聰明反手", {"is_smart_flip_entry": True}


# ===========================================================================
# 唯一最終總閘門：final_entry_gate()（嚴禁任何 bypass / 盤中搶跑 / 死魚窄通道）
# ===========================================================================
LOBSTER_DEAD_FISH_TOTAL_WIDTH_FEE_MULT = 3.5
LOBSTER_OPEN_WINDOW_MAX_SEC = 10.0


def final_entry_gate(
    side: str,
    closed_1m,
    closed_3m,
    quote_val: float,
    *,
    closed_5m=None,
    has_active_position: bool = False,
    open_orders_count: int = 0,
    current_bar_open_ms: int = 0,
    last_entry_1m_bar_ms: int = 0,
    recent_entry_timestamps_ms: list[int] | None = None,
    consecutive_sl_count: int = 0,
    bars_since_last_exit: int = 999,
    last_closed_side: str = "",
    last_exit_price: float = 0.0,
    crossed_mid_after_exit: bool = False,
    recovered_from_data_suspended_bars: int = 999,
    now_ms: int | None = None,
    fee_rate: float = 0.0005,
) -> tuple[bool, str, str, dict]:
    """Single mandatory entry gate for ALL LONG/SHORT entries (zero bypasses allowed).

    1. Enforces closed-bar open window: only within first 3 seconds of new 1M bar.
    2. Enforces dead-fish narrow channel circuit breaker: total 1M KC width > 3.5x round-trip taker fee.
    3. Enforces full symmetric LONG/SHORT firewall (MA1/MA3 position & slope, midline, candle color, 1.8x room).
    """
    # 1. 封死盤中未收盤搶跑：僅允許在新 1M K 線開盤後的前 10 秒內完成評估（統一秒/毫秒單位）
    if current_bar_open_ms > 0 and now_ms is not None:
        _now_val = float(now_ms)
        _bar_val = float(current_bar_open_ms)
        if _now_val < 1e11:
            _now_val *= 1000.0
        if _bar_val < 1e11:
            _bar_val *= 1000.0
        elapsed_sec = (_now_val - _bar_val) / 1000.0
        if elapsed_sec > LOBSTER_OPEN_WINDOW_MAX_SEC or elapsed_sec < -2.0:
            code = "BLOCKED_INTRABAR_WINDOW_EXPIRED"
            return False, code, lobster_firewall_zh_label(code), {"elapsed_sec": round(elapsed_sec, 3)}

    # 2. 死魚橫盤總寬度熔斷：整條 1M KC 總寬度 (upper - lower) > 雙邊手續費 × 3.5
    if closed_1m is not None and len(closed_1m) >= 1 and quote_val > 0:
        c_upper = float(closed_1m.iloc[-1]["kc_upper"])
        c_lower = float(closed_1m.iloc[-1]["kc_lower"])
        total_width = max(0.0, c_upper - c_lower)
        round_trip_fee_dist = quote_val * (2.0 * max(float(fee_rate), 0.0002))
        if total_width <= LOBSTER_DEAD_FISH_TOTAL_WIDTH_FEE_MULT * round_trip_fee_dist:
            code = "BLOCKED_DEAD_FISH_NARROW_CHANNEL"
            return False, code, lobster_firewall_zh_label(code), {
                "total_width": total_width,
                "min_total_width": LOBSTER_DEAD_FISH_TOTAL_WIDTH_FEE_MULT * round_trip_fee_dist,
            }

    # 3. 強制執行完整多空雙向最高防火牆
    return evaluate_lobster_symmetric_firewall(
        side,
        closed_1m,
        closed_3m,
        quote_val,
        closed_5m=closed_5m,
        has_active_position=has_active_position,
        open_orders_count=open_orders_count,
        current_1m_bar_ms=current_bar_open_ms,
        last_entry_1m_bar_ms=last_entry_1m_bar_ms,
        recent_entry_timestamps_ms=recent_entry_timestamps_ms,
        consecutive_sl_count=consecutive_sl_count,
        bars_since_last_exit=bars_since_last_exit,
        last_closed_side=last_closed_side,
        last_exit_price=last_exit_price,
        crossed_mid_after_exit=crossed_mid_after_exit,
        recovered_from_data_suspended_bars=recovered_from_data_suspended_bars,
        now_ms=now_ms,
        fee_rate=fee_rate,
    )
