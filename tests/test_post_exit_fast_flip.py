import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.gateway.order_gateway import OrderGateway
from core.models.trading_types import IntentType, Side, TradeIntent
from core.services.post_exit_reentry_guard import (
    evaluate_post_short_close_5m_long_gate,
    evaluate_post_exit_5m_reentry_gate,
    is_fast_flip_window_active,
    post_exit_reentry_problem,
)
from core.services.entry_contract import post_close_reentry_problem


def _frame(rows, interval=None):
    df = pd.DataFrame(rows)
    df["is_closed"] = True
    if interval:
        df.attrs["timeframe_ms"] = interval
    return df


@pytest.mark.parametrize("closed_side,target,sign", [("LONG", "SHORT", -1)])
def test_long_to_short_fast_flip_keeps_existing_confirmation(closed_side, target, sign):
    exit_ts = 1_700_001_800_000
    sm = SimpleNamespace(
        last_closed_side=closed_side,
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        last_closed_timestamp_ms=exit_ts,
        last_exit_candle_ts=exit_ts,
        last_exit_5m_bar_ms=(exit_ts // 300_000) * 300_000,
    )
    mid = 100.0
    m1_rows = []
    for i, (op, cl) in enumerate(((100.0, 100.2), (100.2, 100.5))):
        if sign < 0:
            op, cl = 200.0 - op, 200.0 - cl
        m1_rows.append({"timestamp": exit_ts + 60_000 * (i + 1), "open": op, "close": cl, "atr": 1.0})
    f1 = _frame(m1_rows, 60_000)
    m5 = _frame([
        {"timestamp": exit_ts - 600_000, "open": 100.2, "close": 99.8, "kc_middle": 100.2, "ma5": 100.0, "ma15": 100.4},
        {"timestamp": exit_ts - 300_000, "open": 99.8, "close": 100.1, "kc_middle": 100.1, "ma5": 100.0, "ma15": 100.3},
        {"timestamp": exit_ts, "open": 100.1, "close": 100.2, "kc_middle": mid, "ma5": 100.0, "ma15": 100.2,
         "kc_upper": 102.0, "kc_lower": 98.0},
    ], 300_000)
    # 15m is still strongly aligned with the old position; this is no longer an independent veto.
    m15 = _frame([
        {"timestamp": exit_ts - 1_800_000, "open": 100, "close": 101, "kc_middle": 100, "ma5": 101, "ma15": 100},
        {"timestamp": exit_ts - 900_000, "open": 101, "close": 102, "kc_middle": 100.5, "ma5": 101.5, "ma15": 100.5},
        {"timestamp": exit_ts, "open": 102, "close": 103, "kc_middle": 100.3, "ma5": 102, "ma15": 101},
    ], 900_000)
    # Reflect prices and channel mid for SHORT direction.
    if sign < 0:
        m5["open"], m5["close"], m5["kc_middle"], m5["ma5"], m5["ma15"] = [200-m5[k] for k in ("open", "close", "kc_middle", "ma5", "ma15")]
        for key in ("open", "close", "kc_middle", "ma5", "ma15"):
            m15[key] = 200 - m15[key]
        quote = 99.5
    else:
        quote = 100.5
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side=target, symbol="TEST/USDT", quote=quote,
        frame_1m=f1, frame_5m=m5, frame_15m=m15,
        current_1m_bar_ms=exit_ts + 60_000, signal_bar_ms=exit_ts + 60_000,
    )
    assert ok is True
    assert reason == "PERMIT_POST_EXIT_FAST_FLIP"


def _short_exit_5m_frames(exit_ts):
    exit_5m_bar = (exit_ts // 300_000) * 300_000
    next_5m_bar = exit_5m_bar + 300_000
    frame_1m = _frame([
        {
            "timestamp": next_5m_bar + 60_000,
            "open": 101.0,
            "close": 100.7,
            "atr": 1.0,
        },
    ], 60_000)
    frame_5m = _frame([
        {
            "timestamp": next_5m_bar - 600_000,
            "open": 99.0,
            "close": 99.2,
            "kc_middle": 99.1,
            "ma5": 99.0,
            "ma15": 99.0,
        },
        {
            "timestamp": next_5m_bar - 300_000,
            "open": 99.2,
            "close": 99.7,
            "kc_middle": 99.5,
            "ma5": 99.4,
            "ma15": 99.2,
        },
        {
            "timestamp": next_5m_bar,
            "open": 99.7,
            "close": 100.8,
            "kc_middle": 100.2,
            "ma5": 100.1,
            "ma15": 99.8,
        },
    ], 300_000)
    frame_1m.attrs["df_5m"] = frame_5m
    return frame_1m, frame_5m, next_5m_bar


def test_short_close_allows_long_on_new_5m_confirmation_without_two_1m_bars():
    exit_ts = 1_700_001_800_000
    frame_1m, frame_5m, new_5m_bar = _short_exit_5m_frames(exit_ts)
    sm = SimpleNamespace(
        last_closed_side="SHORT",
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        last_closed_timestamp_ms=exit_ts,
        last_exit_candle_ts=exit_ts,
        last_exit_5m_bar_ms=(exit_ts // 300_000) * 300_000,
    )

    ok, reason, evidence = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm,
        target_side="LONG",
        symbol="TEST/USDT",
        quote=101.0,
        frame_1m=frame_1m,
        frame_5m=frame_5m,
        current_1m_bar_ms=new_5m_bar + 120_000,
        signal_bar_ms=new_5m_bar,
    )

    assert ok is True
    assert reason == "PERMIT_POST_EXIT_5M_SHORT_TO_LONG"
    assert evidence["bar_5m_ms"] == new_5m_bar


def test_account_post_exit_gate_accepts_5m_long_without_two_1m_bars():
    exit_ts = 1_700_001_800_000
    frame_1m, frame_5m, _ = _short_exit_5m_frames(exit_ts)
    account = SimpleNamespace(
        positions={},
        trades=[],
        last_closed_at={"TEST/USDT": exit_ts},
        last_closed_trades={"TEST/USDT": {
            "side": "short",
            "timestamp_ms": exit_ts,
            "reason": "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        }},
    )

    reason = post_exit_reentry_problem(
        account, "TEST/USDT", "LONG", frame_1m, quote=101.0,
    )

    assert reason is None


def test_post_close_contract_revalidates_5m_authority_without_15m_alignment(monkeypatch):
    exit_ts = 1_700_001_800_000
    frame_1m, frame_5m, new_5m_bar = _short_exit_5m_frames(exit_ts)
    closed_rows = []
    for index in range(22):
        timestamp = new_5m_bar + index * 60_000
        closed_rows.append({
            "timestamp": timestamp,
            "open": 100.0 + index,
            "high": 101.0 + index,
            "low": 99.0 + index,
            "close": 100.5 + index,
            "volume": 10.0,
            "kc_upper": 110.0 + index,
            "kc_middle": 100.0 + index,
            "kc_lower": 90.0 + index,
            "ma5": 100.0 + index,
            "ma15": 99.0 + index,
            "atr": 1.0,
            "is_closed": True,
        })
    live_row = {**closed_rows[-1], "timestamp": closed_rows[-1]["timestamp"] + 60_000, "is_closed": False}
    live_frame = _frame([*closed_rows, live_row], 60_000)
    live_frame.loc[live_frame.index[-1], "is_closed"] = False
    live_frame.attrs["snapshot_ms"] = time.time() * 1000.0
    live_frame.attrs["df_5m"] = frame_5m
    account = SimpleNamespace(
        positions={},
        last_closed_at={"TEST/USDT": exit_ts},
        last_closed_trades={"TEST/USDT": {
            "side": "SHORT",
            "timestamp_ms": exit_ts,
            "reason": "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        }},
        _macro_trend_frame_5m={"TEST/USDT": frame_5m},
        _macro_trend_frame_15m={},
    )
    monkeypatch.setattr(
        "core.services.market_consolidation_filter.evaluate_market_blacklist",
        lambda *args, **kwargs: (False, "", {}),
    )
    context = {
        "entry_authority": "HTF_ONLY",
        "entry_gate_quote": 101.0,
        "frame_5m": frame_5m,
        "channel_confirmation_bar_id": new_5m_bar,
        "post_exit_5m_short_to_long": {
            "exit_side": "SHORT",
            "exit_reason": "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
            "exit_timestamp_ms": exit_ts,
            "exit_5m_bar_ms": (exit_ts // 300_000) * 300_000,
            "bar_5m_ms": new_5m_bar,
        },
    }

    problem = post_close_reentry_problem(
        account, "TEST/USDT", "LONG", live_frame,
        entry_context=context, reason="HTF_POST_EXIT_SHORT_TO_LONG_5M",
    )

    assert problem is None


@pytest.mark.parametrize("exit_reason", [
    "EXIT_BY_HARD_STOP_LOSS",
    "MANUAL_CLOSE_SHORT",
])
def test_short_to_long_5m_gate_rejects_risk_and_manual_closes(exit_reason):
    exit_ts = 1_700_001_800_000
    frame_1m, frame_5m, _ = _short_exit_5m_frames(exit_ts)

    allowed, reason, _ = evaluate_post_short_close_5m_long_gate(
        closed_side="SHORT",
        exit_reason=exit_reason,
        exit_timestamp_ms=exit_ts,
        exit_5m_bar_ms=(exit_ts // 300_000) * 300_000,
        frame_1m=frame_1m,
        frame_5m=frame_5m,
        quote=101.0,
    )

    assert allowed is False
    assert reason == "BLOCKED_POST_SHORT_5M_LONG_EXIT_NOT_NORMAL"


def test_short_to_long_5m_gate_rejects_pre_exit_confirmation():
    exit_ts = 1_700_001_800_000
    frame_1m, frame_5m, _ = _short_exit_5m_frames(exit_ts)

    allowed, reason, _ = evaluate_post_short_close_5m_long_gate(
        closed_side="SHORT",
        exit_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        exit_timestamp_ms=exit_ts,
        exit_5m_bar_ms=(exit_ts // 300_000) * 300_000,
        frame_1m=frame_1m,
        frame_5m=frame_5m.iloc[:-1],
        quote=101.0,
    )

    assert allowed is False
    assert reason == "BLOCKED_POST_SHORT_5M_LONG_DATA_INVALID"


def test_order_gateway_rejects_short_intent_with_short_to_long_context(monkeypatch):
    monkeypatch.setattr("core.gateway.order_gateway.CLOSE_ONLY_MODE", False)
    intent = TradeIntent(
        intent_type=IntentType.OPEN_SHORT,
        symbol="TEST/USDT",
        side=Side.SHORT,
        price=100.0,
        amount_usdt=100.0,
        extra={"post_exit_5m_short_to_long": {"exit_side": "SHORT"}},
    )

    result = asyncio.run(OrderGateway().execute_intent(intent, current_price=100.0))

    assert result.success is False
    assert result.message == "BLOCKED_POST_EXIT_5M_SHORT_TO_LONG_INVALID_SIDE"


def test_risk_exit_blocks_and_expired_normal_short_to_long_uses_5m_gate():
    exit_ts = 1_700_001_800_000
    sm = SimpleNamespace(
        last_closed_side="SHORT",
        last_closed_reason="EXIT_BY_HARD_STOP_LOSS",
        last_closed_timestamp_ms=exit_ts,
        last_exit_candle_ts=exit_ts,
        last_exit_5m_bar_ms=(exit_ts // 300_000) * 300_000,
    )
    f1 = _frame([
        {"timestamp": exit_ts + 60_000, "open": 100, "close": 101, "atr": 1},
        {"timestamp": exit_ts + 120_000, "open": 101, "close": 102, "atr": 1},
    ], 60_000)
    f5 = _frame([
        {"timestamp": exit_ts - 600_000, "open": 100, "close": 99, "kc_middle": 100, "ma5": 99, "ma15": 100},
        {"timestamp": exit_ts - 300_000, "open": 99, "close": 100, "kc_middle": 100, "ma5": 99, "ma15": 100},
        {"timestamp": exit_ts, "open": 100, "close": 101, "kc_middle": 100, "ma5": 100, "ma15": 100},
    ], 300_000)
    ok, code, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", quote=101.5, frame_1m=f1, frame_5m=f5,
        current_1m_bar_ms=exit_ts + 60_000, signal_bar_ms=exit_ts + 60_000,
    )
    assert ok is False
    assert code == "BLOCKED_FLIP_FORBIDDEN_AFTER_RISK_EXIT"

    sm.last_closed_reason = "EXIT_BY_HTF_5M_MIDLINE_REVERSAL"
    f1, f5, new_5m_bar = _short_exit_5m_frames(exit_ts)
    now = exit_ts + 660_000
    ok, code, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", quote=101.0, frame_1m=f1,
        frame_5m=f5, current_1m_bar_ms=now, signal_bar_ms=new_5m_bar,
    )
    assert ok is True
    assert code == "PERMIT_POST_EXIT_5M_SHORT_TO_LONG"


@pytest.mark.parametrize("closed_side,target,sign", [("LONG", "SHORT", -1)])
def test_account_entry_contract_accepts_valid_fast_flip_symmetrically(closed_side, target, sign):
    exit_ts = 1_700_001_800_000
    m1 = _frame([
        {"timestamp": exit_ts + 60_000, "open": 100, "close": 100.2, "atr": 1},
        {"timestamp": exit_ts + 120_000, "open": 100.2, "close": 100.5, "atr": 1},
    ], 60_000)
    m5 = _frame([{"timestamp": exit_ts, "kc_middle": 100.0, "kc_upper": 102.0, "kc_lower": 98.0}], 300_000)
    m15 = _frame([{"timestamp": exit_ts, "kc_middle": 100.3}], 900_000)
    if sign < 0:
        m1["open"], m1["close"] = 200 - m1["open"], 200 - m1["close"]
        m5["kc_middle"], m5["kc_upper"], m5["kc_lower"] = 200-m5["kc_middle"], 200-m5["kc_lower"], 200-m5["kc_upper"]
        m15["kc_middle"] = 200 - m15["kc_middle"]
        price = 99.5
    else:
        price = 100.5
    m1.attrs["df_5m"] = m5
    m1.attrs["df_15m"] = m15
    account = SimpleNamespace(
        positions={}, trades=[], last_closed_at={},
        last_closed_trades={"TEST/USDT": {
            "side": closed_side.lower(), "timestamp_ms": exit_ts,
            "reason": "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        }},
    )
    assert is_fast_flip_window_active(account, "TEST/USDT", target, now_ms=exit_ts + 180_000)
    assert post_exit_reentry_problem(account, "TEST/USDT", target, m1, price) is None


def test_abnormal_exit_never_authorizes_fast_flip():
    exit_ts = 1_700_001_800_000
    account = SimpleNamespace(
        last_closed_trades={"TEST/USDT": {
            "side": "short", "timestamp_ms": exit_ts,
            "reason": "EXIT_BY_ABNORMAL_WATERFALL_CIRCUIT_BREAKER",
        }},
        trades=[],
    )
    assert not is_fast_flip_window_active(account, "TEST/USDT", "LONG", now_ms=exit_ts + 60_000)
