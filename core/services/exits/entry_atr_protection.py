"""Channel Swing ATR observations and peak exits, without an initial ATR stop."""
import math
import time

from core.services.exits.dual_track_exit_service import DUAL_TRACK_STATE_KEYS as STATE_KEYS
from core.services.exits.peak_trailing_exit import channel_swing_exit_allowed
from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED


def valid_entry_atr(value):
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (TypeError, ValueError, OverflowError):
        return False


def channel_strategy_exit_grace_active(position, meta=None, now=None):
    from core.config import MIN_HOLD_SEC_FOR_STRATEGY_EXIT

    meta = meta or {}
    hold_seconds = MIN_HOLD_SEC_FOR_STRATEGY_EXIT
    if (hold_seconds <= 0
            or str(position.get("entry_mode") or meta.get("entry_mode") or "").upper()
            != "CHANNEL_SWING"):
        return False
    try:
        opened_at = float(position.get("open_timestamp") or meta.get("open_timestamp"))
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(opened_at) or opened_at <= 0:
        return False
    return (time.time() if now is None else float(now)) - opened_at < hold_seconds


def clear_channel_strategy_exit_pending(position, meta):
    pending_keys = (
        "pending", "trigger", "trigger_bar_ms", "trigger_open",
        "trigger_atr", "trigger_price", "trigger_confirmed_ms",
    )
    changed = False
    for source in (position, meta):
        state = source.get("peak_trailing_state")
        if isinstance(state, dict):
            for key in pending_keys:
                changed = state.pop(key, None) is not None or changed
        for key in pending_keys:
            changed = source.pop(key, None) is not None or changed
    return changed


def initialize_atr_protection(position, entry_price, side, atr, initial_stop=None):
    from core.services.exit_service import initialize_chandelier
    from core.services.exits.peak_trailing_exit import channel_initial_stop_disabled
    initialize_chandelier(position, entry_price, side, atr, initial_stop=initial_stop,
                          initial_stop_enabled=(
                              POSITION_HARD_STOPS_ENABLED
                              and not channel_initial_stop_disabled(position)
                          ))


def atr_exit_reason(position, price, frame=None):
    from core.services.exits.dual_track_exit_service import DualTrackExitStrategy
    return DualTrackExitStrategy().evaluate_exit(position, frame, current_price=price)


def check_trend_lock_exit_permission(position, frame, price) -> bool:
    """
    大週期不變一單到底總鎖定 (Trend Lock Master Permission):
    只要大週期順勢未變（空單 KC向下且價格在 KC中軌下方；多單 KC向上且價格在 KC中軌上方），
    entry_atr_protection 輪詢通道一律禁止因短線小反彈、回踩中軌或 MA3 金叉/死叉平倉！
    唯有中軌已確認反轉，且價格離開趨勢區後才放行一般結構出場；緊急硬風控另行處理。
    """
    if frame is None or len(frame) < 2:
        return False

    side = str(position.get("side", "")).upper()
    try:
        from core.services.candle_data import closed_entry_candles
        closed_for_turn = closed_entry_candles(frame)
        if len(closed_for_turn) < 3:
            return False
        mids = [float(value) for value in closed_for_turn.tail(3)["kc_middle"]]
        if not all(math.isfinite(value) and value > 0 for value in mids):
            return False
        midline_reversed = (
            mids[1] >= mids[0] and mids[2] < mids[1]
            if side == "LONG"
            else mids[1] <= mids[0] and mids[2] > mids[1]
            if side == "SHORT"
            else False
        )
        if not midline_reversed:
            return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False

    df = frame.copy()
    last_closed = bool(df.iloc[-1].get("is_closed", True))
    closed_k = df.iloc[-2] if (not last_closed and len(df) >= 2) else df.iloc[-1]
    prev_closed_k = df.iloc[-3] if (not last_closed and len(df) >= 3) else df.iloc[-2]

    c_close = float(closed_k.get("close", price))
    c_open = float(closed_k.get("open", c_close))
    kc_u = float(closed_k.get("kc_upper", 0.0))
    kc_lo = float(closed_k.get("kc_lower", 0.0))
    kc_mid = float(closed_k.get("kc_middle", (kc_u + kc_lo) / 2.0))
    prev_kc_mid = float(prev_closed_k.get("kc_middle", kc_mid))
    entry_p = float(position.get("entry_price") or 0.0)

    if side == "SHORT":
        # 中軌已轉向後，仍須離開趨勢區才允許普通結構出場。
        if kc_mid <= prev_kc_mid + 1e-9 or c_close <= kc_mid or price <= kc_mid:
            return False
        # 3. 突破中軌且自最低價反彈 >= 1.8%
        trough_p = float(position.get("trough_price") or position.get("lowest_price") or entry_p)
        if trough_p > 0 and entry_p > 0 and ((entry_p - trough_p) / entry_p >= 0.015) and c_close > trough_p * 1.018 and price > trough_p * 1.018:
            return True
        return False

    elif side == "LONG":
        # 中軌已轉向後，仍須離開趨勢區才允許普通結構出場。
        if kc_mid >= prev_kc_mid - 1e-9 or c_close >= kc_mid or price >= kc_mid:
            return False
        # 3. 跌破中軌且自最高價回撤 >= 1.8%
        peak_p = float(position.get("highest_price") or entry_p)
        if peak_p > 0 and entry_p > 0 and ((peak_p - entry_p) / entry_p >= 0.015) and c_close < peak_p * 0.982 and price < peak_p * 0.982:
            return True
        return False

    return False


async def enforce_atr_protection(account, symbol, price):
    """Observe peak exits even when the strategy scan is delayed."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol):
        return False
    import copy
    position = account.positions.get(symbol)
    if not position:
        return False
    meta = account.position_meta.setdefault(symbol, {})
    previous_meta = copy.deepcopy(meta)
    for key in STATE_KEYS:
        if key not in position and key in meta:
            position[key] = copy.deepcopy(meta[key])
    from core.services.exits.peak_trailing_exit import migrate_peak_state
    migrate_peak_state(position, meta)
    entry_mode = str(position.get("entry_mode") or meta.get("entry_mode") or "").upper()

    from core.symbol_aliases import is_auto_entry_symbol
    from core.services.swing_pivot_rules import (
        is_pivot_cycle_position,
        is_pivot_cycle_safety_exit,
    )

    pivot_cycle = is_pivot_cycle_position(position)
    short_trend_hold = False
    frame = None
    if is_auto_entry_symbol(symbol):
        frame_provider = getattr(account, "channel_exit_frame_provider", None)
        frame = frame_provider(symbol) if callable(frame_provider) else None
        if frame is None:
            frame = getattr(account, "_channel_exit_frames", {}).get(symbol)
        from core.paper_account import PaperAccount
        if isinstance(account, PaperAccount):
            from core.services.paper_dual_trend_policy import paper_exit_reason

            paper_reason = paper_exit_reason(position, frame, price)
            if paper_reason:
                account.log(
                    f"PAPER_DUAL_TREND_EXIT symbol={symbol} side={position.get('side')} "
                    f"reason={paper_reason}",
                    "WARNING",
                )
                from core.services.execution_manager import ExecutionManager

                return bool(await ExecutionManager.close_position(
                    account=account,
                    symbol=symbol,
                    price=price,
                    reason=paper_reason,
                    meta={"raw_df": frame, "is_bar_closed": False},
                ))
            # Paper positions use the shared, explicitly authorized policy
            # above; do not fall through to the legacy ATR/pivot exit rules.
            return False
        from core.gates.ultimate_short_exit_gatekeeper import (
            UltimateShortExitGatekeeper,
        )
        structure_exit_reason = UltimateShortExitGatekeeper.structure_exit_candidate(
            symbol, position, meta, price, frame,
        )
        if structure_exit_reason and any(
            token in str(structure_exit_reason).upper()
            for token in ("HARD_STOP", "CIRCUIT_BREAKER", "HARD_SL")
        ):
            if not pivot_cycle or is_pivot_cycle_safety_exit(structure_exit_reason):
                account.log(
                    f"KC_STRUCTURE_EXIT symbol={symbol} "
                    f"side={position.get('side')} reason={structure_exit_reason}",
                    "WARNING",
                )
                closed = await account.close_position(
                    symbol, price, structure_exit_reason, is_manual=True,
                )
                if not closed:
                    account.log(
                        f"KC_STRUCTURE_EXIT_RETRY_PENDING symbol={symbol} "
                        f"reason={structure_exit_reason}",
                        "WARNING",
                    )
                return bool(closed)
            account.log(
                f"PIVOT_CYCLE_VETO_NON_PIVOT_EXIT symbol={symbol} "
                f"reason={structure_exit_reason}",
                "INFO",
            )
        if pivot_cycle:
            from core.config import TAKER_FEE_RATE, SLIPPAGE_PCT
            from core.services.exits.peak_trailing_exit import evaluate_peak_trailing

            lock_or_stop = evaluate_peak_trailing(
                position, price, time.time() * 1000,
                atr=float(position.get("entry_atr") or position.get("atr") or 0.0),
                fee=TAKER_FEE_RATE, slippage=SLIPPAGE_PCT,
            )
            observed = {key: copy.deepcopy(position[key]) for key in STATE_KEYS if key in position}
            meta.update(observed)
            if previous_meta != meta:
                account.save_state()
            if lock_or_stop is not None:
                reason = lock_or_stop["type"]
                if reason == "EXIT_INITIAL_ATR_HARD_STOP":
                    return await account.close_position(
                        symbol, price, reason, is_manual=True,
                    )
                if reason == "EXIT_BY_GROSS_STAGED_PROFIT_LOCK":
                    from core.services.exits.priority_exit_manager import (
                        _kc_midline_direction_reversed,
                    )
                    if _kc_midline_direction_reversed(position, frame):
                        return await account.close_position(
                            symbol, price, reason, is_manual=True,
                        )
                    account.log(
                        f"HOLD_KC_MIDLINE_DIRECTION_UNCHANGED symbol={symbol} "
                        f"side={position.get('side')} reason={reason}",
                        "INFO",
                    )

            from core.gates.holding_protection_gate import has_confirmed_true_pivot

            confirmed, pivot_type, pivot_evidence = has_confirmed_true_pivot(
                position, frame, price,
            )
            if confirmed:
                account.log(
                    f"PIVOT_CYCLE_WAIT_RAIL_TURN symbol={symbol} "
                    f"side={position.get('side')} pivot={pivot_type}; "
                    "atomic reversal remains with the unified exit pipeline",
                    "INFO",
                )
            account.log(
                f"PIVOT_CYCLE_HOLD symbol={symbol} side={position.get('side')} "
                f"reason=WAIT_TRUE_PIVOT",
                "INFO",
            )
            return False
        from core.services.exits.strict_true_pivot import profitable_true_pivot_exit
        pivot = profitable_true_pivot_exit(position, frame, meta, quote=price)
        if pivot is not None:
            account.log(
                f"TRUE_PIVOT_WAIT_RAIL_TURN symbol={symbol} "
                f"side={position.get('side')} reason={pivot[0]}; "
                "hold until the authorized KC rail-turn signal",
                "INFO",
            )
        from core.services.exits.kc_true_extreme_exit import (
            evaluate_kc_true_extreme_exit,
        )
        stamp_ms = (
            float(frame.iloc[-1]["timestamp"]) + 2000
            if frame is not None and len(frame) > 0 and "timestamp" in frame.iloc[-1]
            else time.time() * 1000
        )
        kc_exit, state_changed = evaluate_kc_true_extreme_exit(
            position, frame, price, stamp_ms, meta,
        )
        if kc_exit is not None and kc_exit[0] in (
            "EXIT_BY_TRUE_PEAK_EXTREME_REVERSAL",
            "EXIT_BY_TRUE_VALLEY_EXTREME_REVERSAL",
        ):
            from core.services.exits.priority_exit_manager import (
                _kc_midline_direction_reversed,
            )
            if not _kc_midline_direction_reversed(position, frame):
                account.log(
                    f"HOLD_KC_MIDLINE_DIRECTION_UNCHANGED symbol={symbol} "
                    f"side={position.get('side')} reason={kc_exit[0]}",
                    "INFO",
                )
                state = position.get("kc_true_extreme_exit_state")
                if isinstance(state, dict):
                    state["pending"] = None
                meta_state = meta.get("kc_true_extreme_exit_state")
                if isinstance(meta_state, dict):
                    meta_state["pending"] = None
                kc_exit = None
        if state_changed:
            account.save_state()
        if kc_exit is not None and kc_exit[0] == "EXIT_BY_MA3_KC_RAIL_TURN":
            exit_reason, exit_details = kc_exit
            side = str(position.get("side", "")).upper()
            exit_cause = str(exit_details.get("cause") or "")

            # ═════════════════════════════════════════════════════════════════
            # 【趨勢保護鎖 Trend Shield：趨勢向上/向下中途回踩強制不平倉】
            # ═════════════════════════════════════════════════════════════════
            trend_shield_hold = False
            if frame is not None and len(frame) >= 1:
                curr_bar = frame.iloc[-1]
                prev_bar = frame.iloc[-2] if len(frame) >= 2 else curr_bar
                close_p = float(curr_bar.get("close", price))
                mid_p = float(curr_bar.get("kc_middle", curr_bar.get("kc_basis", 0.0)))
                prev_mid_p = float(prev_bar.get("kc_middle", mid_p))
                ma15_p = float(curr_bar.get("ma15", mid_p))
                upper_p = float(curr_bar.get("kc_upper", 0.0))
                lower_p = float(curr_bar.get("kc_lower", 0.0))

                from core.services.market_signal_analyzer import evaluate_frame_market_signal
                market_signal = evaluate_frame_market_signal(frame, price)
                if side == "LONG":
                    # 大趨勢依然向上：KC 中軌走平或向上，且收盤/即時價守在 KC 中軌與 MA15 之上
                    is_trend_up = (mid_p >= prev_mid_p - 0.0001) and (close_p >= min(mid_p, ma15_p) or price >= min(mid_p, ma15_p))
                    # 或者依然在 KC 上軌外狂飆
                    is_outer_run = upper_p > 0 and (close_p > upper_p or price > upper_p)
                    # 或者符合多頭健康回調續抱 (HOLD_LONG)
                    is_market_hold = (market_signal.get("action") == "HOLD_LONG")
                    if is_trend_up or is_outer_run or is_market_hold:
                        trend_shield_hold = True
                elif side == "SHORT":
                    # 大趨勢依然向下：KC 中軌走平或向下，且收盤/即時價壓在 KC 中軌與 MA15 之下
                    is_trend_down = (mid_p <= prev_mid_p + 0.0001) and (close_p <= max(mid_p, ma15_p) or price <= max(mid_p, ma15_p))
                    # 或者依然在 KC 下軌外狂跌
                    is_outer_run = lower_p > 0 and (close_p < lower_p or price < lower_p)
                    # 或者符合空頭次級反彈續抱 (HOLD_SHORT)
                    is_market_hold = (market_signal.get("action") == "HOLD_SHORT")
                    if is_trend_down or is_outer_run or is_market_hold:
                        trend_shield_hold = True

            # 只要趨勢保護鎖生效，中途的盤中回踩或普通觸軌一律強制不平倉，繼續死抱主升/主跌段！
            if trend_shield_hold and exit_cause in (
                "INTRADAY_PEAK_PULLBACK",
                "INTRADAY_TROUGH_REBOUND",
                "KC_MIDLINE_TOUCH",
                "KC_MIDLINE_RECLAIM_CLOSE",
                "EXIT_BY_KC_MIDLINE_RETRACE",
                "EXIT_BY_SHORT_CONFIRMED_KC_MIDLINE_REVERSAL",
            ):
                account.log(
                    f"🛡️ [TREND_SHIELD] symbol={symbol} side={side} "
                    f"大趨勢保持完整 ({market_signal.get('status', '')})，中途回踩強制不平倉！繼續抱牢主波段 (cause={exit_cause})",
                    "INFO",
                )
                state = position.get("kc_true_extreme_exit_state")
                if isinstance(state, dict):
                    state["pending"] = None
                meta_state = meta.get("kc_true_extreme_exit_state")
                if isinstance(meta_state, dict):
                    meta_state["pending"] = None
                return False

            # ⚠️ 【四大離場門檻總鎖定】：未滿足離場門檻，絕對一票否決平倉！
            # 🚨 極端安全風控例外 (Waterfalls / Hard SL / Disasters / True Reversals 100% 豁免總鎖定)
            from core.services.math_execution_gate import is_emergency_exit
            is_reversal_exit = exit_reason in (
                "EXIT_BY_TRUE_VALLEY_EXTREME_REVERSAL",
                "EXIT_BY_TRUE_PEAK_EXTREME_REVERSAL",
                "EXIT_SHORT_TREND_REVERSAL",
                "EXIT_LONG_TREND_REVERSAL",
                "OPPOSITE_KC_BAND_BREACH",
            )
            if not is_emergency_exit(exit_reason) and not is_reversal_exit and not check_trend_lock_exit_permission(position, frame, price):
                account.log(
                    f"🛡️ [TREND_LOCK_MASTER_VETO] symbol={symbol} side={position.get('side')} "
                    f"未滿足四大極限離場門檻，entry_atr_protection 一票否決 KC 結構平倉，強制續抱！(reason={exit_reason})",
                    "INFO",
                )
                state = position.get("kc_true_extreme_exit_state")
                if isinstance(state, dict):
                    state["pending"] = None
                meta_state = meta.get("kc_true_extreme_exit_state")
                if isinstance(meta_state, dict):
                    meta_state["pending"] = None
                return False

            account.log(
                f"KC_STRUCTURE_EXIT symbol={symbol} "
                f"side={position.get('side')} reason={exit_reason} "
                f"details={exit_details}",
                "WARNING",
            )
            closed = await account.close_position(
                symbol, price, f"{entry_mode} {exit_reason}", is_manual=True,
            )
            if not closed:
                account.log(
                    f"KC_STRUCTURE_EXIT_RETRY_PENDING symbol={symbol} "
                    f"reason={exit_reason}",
                    "WARNING",
                )
            return True

        if entry_mode == "CHANNEL_SWING" and position.get("side") == "SHORT":
            from core.services.exits.short_oversold_exit import (
                STATE_KEY as SHORT_OVERSOLD_STATE_KEY,
                TREND_HOLD_STATE_KEY,
                short_bearish_trend_in_frame,
            )
            short_trend_hold = short_bearish_trend_in_frame(frame) is not False
            position[TREND_HOLD_STATE_KEY] = short_trend_hold
            meta[TREND_HOLD_STATE_KEY] = short_trend_hold
            oversold_state = (
                position.get(SHORT_OVERSOLD_STATE_KEY)
                or meta.get(SHORT_OVERSOLD_STATE_KEY)
            )
            if isinstance(oversold_state, dict):
                oversold_state["bearish_trend_hold_active"] = short_trend_hold
                if short_trend_hold:
                    oversold_state["partial_exit_pending"] = False
                    oversold_state["reversal_confirmed"] = False
                    oversold_state["full_exit_pending"] = False
                    oversold_state.pop("reversal_bar_ms", None)
                    oversold_state.pop("full_exit_price", None)
                position[SHORT_OVERSOLD_STATE_KEY] = copy.deepcopy(oversold_state)
                meta[SHORT_OVERSOLD_STATE_KEY] = copy.deepcopy(oversold_state)

    decision = None
    if entry_mode == "CHANNEL_SWING":
        from core.config import TAKER_FEE_RATE, SLIPPAGE_PCT
        from core.services.exits.peak_trailing_exit import evaluate_peak_trailing
        decision = evaluate_peak_trailing(
            position, price, time.time() * 1000,
            fee=TAKER_FEE_RATE, slippage=SLIPPAGE_PCT,
        )
        reason = decision["type"] if decision else None
    else:
        reason = atr_exit_reason(position, price)

    if is_auto_entry_symbol(symbol) and reason:
        from core.services.exits.authorized_position_exit import (
            automated_position_exit_allowed,
        )

        if not automated_position_exit_allowed(
            symbol, position, meta, reason, price, is_manual=True, frame=frame,
        ):
            if clear_channel_strategy_exit_pending(position, meta):
                meta.update({
                    key: copy.deepcopy(position[key])
                    for key in STATE_KEYS
                    if key in position
                })
                account.save_state()
            reason = None
            decision = None

    observed = {key: copy.deepcopy(position[key]) for key in STATE_KEYS if key in position}
    meta.update(observed)
    if previous_meta != meta:
        account.save_state()
    if reason == "EXIT_BY_MA3_KC_RAIL_TURN":
        account.log(
            f"RAIL_TURN_WAIT_ATOMIC_FLIP symbol={symbol} side={position.get('side')} "
            "exit authority remains with the unified position-flip pipeline",
            "INFO",
        )
        return False
    if not reason:
        return False
    if entry_mode == "CHANNEL_SWING":
        trigger = decision.get("trigger") if decision else None
        if not channel_swing_exit_allowed(decision.get("type"), trigger):
            if clear_channel_strategy_exit_pending(position, meta):
                meta.update({key: copy.deepcopy(position[key])
                             for key in STATE_KEYS if key in position})
                account.save_state()
            account.log(
                f"TREND_EXIT_GATE symbol={symbol} side={position.get('side')} "
                f"rule=PROFIT_LOCK_OR_VERIFIED_PIVOT reason=HOLD_UNAUTHORIZED_ACCOUNT_POLL "
                f"trigger={trigger}",
                "INFO",
            )
            return False
    trigger = decision.get("trigger") if decision else None
    if (entry_mode == "CHANNEL_SWING"
            and channel_strategy_exit_grace_active(position, meta)
            and not channel_swing_exit_allowed(reason, trigger)):
        if clear_channel_strategy_exit_pending(position, meta):
            meta.update({key: copy.deepcopy(position[key])
                         for key in STATE_KEYS if key in position})
            account.save_state()
        return False
    if (entry_mode == "CHANNEL_SWING"
            and not channel_swing_exit_allowed(reason, decision.get("trigger"))):
        state = position.get("peak_trailing_state", {})
        meta_state = meta.get("peak_trailing_state", {})
        pending_keys = ("pending", "trigger", "trigger_bar_ms", "trigger_open",
                        "trigger_atr", "trigger_price", "trigger_confirmed_ms")
        for source in (state, meta_state):
            for key in pending_keys:
                source.pop(key, None)
        for key in pending_keys:
            position.pop(key, None)
            meta.pop(key, None)
        meta.update({key: copy.deepcopy(position[key])
                     for key in STATE_KEYS if key in position})
        account.save_state()
    from core.services.math_execution_gate import is_emergency_exit
    if frame is not None and not is_emergency_exit(reason) and not check_trend_lock_exit_permission(position, frame, price):
        account.log(
            f"🛡️ [TREND_LOCK_MASTER_VETO] symbol={symbol} side={position.get('side')} "
            f"未滿足四大極限離場門檻，entry_atr_protection 一票否決 Channel Swing 平倉，強制續抱！(reason={reason})",
            "INFO",
        )
        return False
    await account.close_position(symbol, price, "Channel Swing " + reason, is_manual=True)
    return True
