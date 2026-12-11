from types import SimpleNamespace
import time

import pandas as pd
import pytest

from core.models.trading_types import PositionStateMachine, Side
from core.services.entry_contract import entry_candle_color_problem
from core.services.mapped_5m_kc import rolling_mapped_5m_kc_midline


def _frame(rows, timeframe_ms):
    frame = pd.DataFrame(rows)
    frame.attrs.update({
        "timeframe_ms": timeframe_ms,
        "is_closed_only": True,
        "trusted_closed": True,
    })
    return frame


def _bar(timestamp, middle, *, close=None, atr=0.5, upper=None, lower=None):
    close = middle if close is None else close
    return {
        "timestamp": timestamp,
        "open": close,
        "high": close + 0.4,
        "low": close - 0.4,
        "close": close,
        "kc_middle": middle,
        "kc_upper": upper if upper is not None else middle + 1.0,
        "kc_lower": lower if lower is not None else middle - 1.0,
        "atr": atr,
        "is_closed": True,
    }


def test_rolling_mapped_5m_midline_changes_each_minute_instead_of_stair_steps():
    base = 1_700_000_000_000
    frame_5m = _frame([_bar(base - 300_000, 100.0)], 300_000)
    frame_1m = _frame([
        _bar(base, 101.0),
        _bar(base + 60_000, 102.0),
        _bar(base + 120_000, 103.0),
    ], 60_000)
    mapped = rolling_mapped_5m_kc_midline(frame_1m, frame_5m)
    assert len(mapped) == 3
    assert mapped[0] < mapped[1] < mapped[2]


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_full_close_then_new_position_resets_partial_tp_state(side):
    state = PositionStateMachine("龙虾/USDT", cooldown_bars_config=0)
    state.on_entry(side, 100.0, 1.0, timestamp_ms=1_700_000_000_000)
    state.current_position.extra["partial_tp_done"] = True
    state.on_close_completed(1.0, timestamp_ms=1_700_000_060_000, reason="BREAKEVEN_STOP")
    assert state.current_position is None
    state.on_entry(side, 99.0, 1.0, timestamp_ms=1_700_000_120_000)
    assert "partial_tp_done" not in state.current_position.extra


@pytest.mark.parametrize(
    "side,trend,close,opening",
    [
        ("LONG", 1.0, 101.0, 101.0),
        ("SHORT", -1.0, 99.0, 99.0),
    ],
)
def test_lobster_doji_is_allowed_only_with_valid_5m_turn(side, trend, close, opening, monkeypatch):
    import core.config
    monkeypatch.setattr(core.config, "PORT", 8006)
    stamp = int(time.time() * 1000) // 60_000 * 60_000
    middle = 100.0
    closed = _bar(stamp - 60_000, middle, close=close)
    live = {
        "timestamp": stamp,
        "open": opening,
        "high": opening + 1.0,
        "low": opening - 1.0,
        "close": opening,
        "kc_middle": middle,
        "is_closed": False,
    }
    frame = pd.DataFrame([closed, live])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": stamp + 1_000,
            "lobster_mapped_5m_turn": {
                "valid": True, "direction": side, "turn_age_1m_bars": 2,
                "kc_middle_1m": middle, "kc_middle_5m": middle,
                "kc_upper_5m": middle + 5, "kc_lower_5m": middle - 5,
                "atr_5m": 2.0,
            },
        "htf_trend_summary": {
            "5m": {"prev_mid": middle - trend * 0.1, "mid": middle},
            "15m": {"prev_mid": middle + trend * 0.1, "mid": middle},
        },
    })
    assert entry_candle_color_problem(frame, close, side, symbol="龙虾/USDT") is None


@pytest.mark.parametrize(
    "side,close,middle,summary",
    [
        ("LONG", 101.0, 100.0, {"prev_mid": 100.0, "mid": 100.0}),
        ("SHORT", 99.0, 100.0, {"prev_mid": 100.0, "mid": 100.0}),
    ],
)
def test_doji_stays_blocked_without_confirmed_htf_trend(side, close, middle, summary, monkeypatch):
    import core.config
    monkeypatch.setattr(core.config, "PORT", 8006)
    stamp = int(time.time() * 1000) // 60_000 * 60_000
    frame = pd.DataFrame([
        _bar(stamp - 60_000, middle, close=close),
        {
            "timestamp": stamp, "open": close, "high": close + 1,
            "low": close - 1, "close": close, "kc_middle": middle,
            "is_closed": False,
        },
    ])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": stamp + 1_000,
        "htf_trend_summary": {"5m": summary, "15m": summary},
    })
    assert entry_candle_color_problem(frame, close, side, symbol="龙虾/USDT") == (
        "BLOCKED_LONG_ON_DOJI_CANDLE" if side == "LONG"
        else "BLOCKED_SHORT_ON_DOJI_CANDLE"
    )


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_lobster_ignores_waterfall_candidate_without_closed_5m_reversal(side, monkeypatch):
    import core.config
    from core.models.trading_types import IntentType, TradeIntent
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=10.0,
        stop_loss_price=0.0, extra={"partial_tp_done": False},
    )
    frame_1m = _frame([_bar(1_700_000_000_000, 100.0, close=101.0)], 60_000)
    waterfall_intent = TradeIntent(
        IntentType.CLOSE_ALL, symbol="龙虾/USDT", side=side,
        price=101.0, reason="EXIT_BY_EXTREME_WATERFALL",
    )

    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "龙虾/USDT", position, frame_1m, 101.0,
        waterfall_intent, False,
    )

    assert active
    assert intent.intent_type == IntentType.NONE
    assert intent.reason == "BLOCKED_LOBSTER_5M_KC_STATE_UNAVAILABLE"


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_live_lobster_waterfall_is_held_without_mapped_midline_reversal(
    side, monkeypatch,
):
    import core.config
    import core.services.exits.abnormal_candle_exit as abnormal_exit
    from core.models.trading_types import PositionStatus
    from core.services.symbol_runner import execute_step4_live_waterfall_exit

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(
        abnormal_exit, "live_adverse_waterfall_evidence",
        lambda *args, **kwargs: {"trigger": "LIVE_ADVERSE_WATERFALL"},
    )
    bar_ms = (1_700_000_000_000 // 60_000) * 60_000
    position = SimpleNamespace(
        side=side, is_active=True, entry_price=100.0, qty=1.0,
        leverage=1.0, extra={},
        to_dict=lambda: {"side": side.value},
    )
    state = SimpleNamespace(
        current_position=position, status=PositionStatus.OPEN,
        save=lambda: None,
    )
    frame = _frame([{
        "timestamp": bar_ms, "open": 100.0, "high": 101.0,
        "low": 99.0, "close": 100.5, "kc_middle": 100.0,
        "is_closed": False,
    }], 60_000)
    frame.attrs.update({"snapshot_ms": bar_ms + 10_000, "df_5m": _frame([
        _bar((bar_ms // 300_000) * 300_000, 100.0),
    ], 300_000)})
    engine = SimpleNamespace(
        _step4_state_machines={"龙虾/USDT": state},
        _channel_exit_frames={"龙虾/USDT": frame}, persist_state=False,
    )

    import asyncio
    closed = asyncio.run(execute_step4_live_waterfall_exit(
        engine, "龙虾/USDT", 100.5, quote_ms=bar_ms + 10_000,
    ))

    assert not closed
    assert state.status == PositionStatus.OPEN


def test_lobster_policy_is_disabled_for_other_service_ports(monkeypatch):
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    import core.config

    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    monkeypatch.setattr(core.config, "PORT", 8010)
    assert lobster_5m_policy_enabled("龙虾/USDT") is False
    monkeypatch.setattr(core.config, "PORT", 8006)
    assert lobster_5m_policy_enabled("龙虾/USDT") is True
    assert lobster_5m_policy_enabled("CAP/USDT") is False


@pytest.mark.parametrize(
    "side,mids,quote",
    [
        (Side.LONG, [100.0, 101.0], 90.0),  # sharp pullback, mapped trend intact
        (Side.SHORT, [100.0, 99.0], 110.0),  # sharp spike, mapped trend intact
    ],
)
def test_lobster_never_closes_on_v_reversal_while_mapped_midline_holds(
    side, mids, quote, monkeypatch,
):
    import core.config
    from core.models.trading_types import IntentType, TradeIntent
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    start = (1_800_000_000_000 // 60_000) * 60_000
    frame = _frame([
        {**_bar(start + i * 60_000, mid, close=quote),
         "mapped_5m_kc_middle": mid}
        for i, mid in enumerate(mids)
    ], 60_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=1.0,
        open_timestamp_ms=start,
        stop_loss_price=0.0,
        extra={"initial_sl": 0.0}, take_profit_price=0.0,
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", position, frame, quote,
        TradeIntent(IntentType.CLOSE_ALL, symbol="LOBSTER/USDT", side=side,
                    price=quote, reason="EXIT_BY_EXTREME_WATERFALL"),
        False,
    )
    assert active
    assert intent.intent_type == IntentType.NONE


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_lobster_exit_does_not_use_5m_mapped_midline(side, monkeypatch):
    import core.config
    from core.models.trading_types import IntentType, TradeIntent
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    start = (1_800_000_000_000 // 300_000) * 300_000
    frame = _frame([_bar(start, 100.0)], 60_000)
    frame.attrs["df_5m"] = _frame([
        _bar(start - 300_000, 100.0),
        _bar(start, 99.0 if side == Side.LONG else 101.0),
    ], 300_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=1.0,
        open_timestamp_ms=start - 60_000,
        stop_loss_price=0.0, take_profit_price=0.0,
        extra={"initial_sl": 0.0},
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", position, frame, 100.0,
        TradeIntent(IntentType.NONE, symbol="LOBSTER/USDT"), False,
    )
    assert active
    assert intent.intent_type == IntentType.NONE


@pytest.mark.parametrize(
    "side,mids",
    [
        (Side.LONG, [99.0, 100.0, 99.0]),
        (Side.SHORT, [101.0, 100.0, 101.0]),
        (Side.LONG, [99.0, 100.0, 101.0]),
        (Side.SHORT, [101.0, 100.0, 99.0]),
    ],
)
def test_lobster_exit_waits_for_1m_atr_data_instead_of_5m_state(
    side, mids, monkeypatch,
):
    import core.config
    from core.models.trading_types import IntentType, TradeIntent
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    start = (1_800_000_000_000 // 300_000) * 300_000
    frame = _frame([_bar(start, 100.0)], 60_000)
    frame.attrs["df_5m"] = _frame([
        _bar(
            start - 300_000 + i * 300_000,
            mid,
            close=(
                mid - 0.5 if (side == Side.LONG and i == 2 and "REVERSAL" in expected)
                else mid + 0.5 if (side == Side.SHORT and i == 2 and "REVERSAL" in expected)
                else mid
            ),
        )
        for i, mid in enumerate(mids)
    ], 300_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=1.0,
        open_timestamp_ms=start,
        stop_loss_price=0.0, take_profit_price=0.0,
        extra={"initial_sl": 0.0},
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", position, frame, 100.0,
        TradeIntent(IntentType.NONE, symbol="LOBSTER/USDT"), False,
    )
    assert active
    assert intent.intent_type == IntentType.NONE


def test_partial_close_does_not_arm_post_exit_reentry_guard():
    from core.services.post_exit_reentry_guard import post_exit_reentry_problem

    account = SimpleNamespace(
        positions={},
        trades=[{
            "symbol": "龙虾/USDT", "action": "CLOSE_PARTIAL",
            "reason": "LOBSTER_PARTIAL_TAKE_PROFIT_50",
        }],
        last_closed_trades={"龙虾/USDT": {
            "symbol": "龙虾/USDT", "action": "CLOSE_PARTIAL",
            "reason": "LOBSTER_PARTIAL_TAKE_PROFIT_50",
        }},
    )
    assert post_exit_reentry_problem(
        account, "龙虾/USDT", "LONG", frame=None, quote=100.0,
    ) is None


def test_partial_done_survives_position_state_restart(tmp_path):
    state = PositionStateMachine("龙虾/USDT", cooldown_bars_config=0)
    position = state.on_entry(
        Side.LONG, 100.0, 2.0, extra={"position_uid": "partial-test"},
    )
    position.extra.update({
        "partial_tp_done": True,
        "partial_tp_closed_qty": 2.0,
        "stop_loss_price": 100.2,
    })
    position.stop_loss_price = 100.2
    path = tmp_path / "state.json"
    state.save_to_file(str(path))

    restored = PositionStateMachine.load_from_file(str(path), "龍蝦/USDT")

    assert restored.current_position.extra["partial_tp_done"] is True
    assert restored.current_position.extra["partial_tp_closed_qty"] == 2.0
    assert restored.current_position.stop_loss_price == 100.2


def test_partial_close_does_not_start_post_exit_reentry_cooldown():
    from core.services.post_exit_reentry_guard import post_exit_reentry_problem

    account = SimpleNamespace(
        trades=[{
            "symbol": "龍蝦/USDT", "action": "CLOSE_PARTIAL",
            "partial_tp_done": True,
        }],
        last_closed_trades={"龙蝦/USDT": {
            "symbol": "龍蝦/USDT", "action": "CLOSE_PARTIAL",
            "partial_tp_done": True,
        }},
    )
    assert post_exit_reentry_problem(
        account, "龍蝦/USDT", "LONG", frame=None, quote=100.0,
    ) is None


def test_mapped_reversal_opens_fresh_opposite_signal_without_15m_or_new_5m_bar(monkeypatch):
    import core.config
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate

    monkeypatch.setattr(core.config, "PORT", 8006)
    now_ms = int(time.time() * 1000)
    exit_ms = (now_ms // 60_000) * 60_000 - 120_000
    frame_1m = _frame([
        {**_bar(exit_ms, 100.5, close=100.2), "open": 100.4},
        {**_bar(exit_ms + 60_000, 100.5, close=101.2), "open": 100.3, "atr": 1.0, "volume": 100.0},
    ], 60_000)
    frame_1m.attrs["df_5m"] = _frame([
        _bar(exit_ms - 600_000, 101.0, atr=1.0),
        _bar(exit_ms - 300_000, 100.5, atr=1.0),
        _bar(exit_ms, 100.7, close=101.1, atr=1.0),
    ], 300_000)
    frame_1m.attrs["df_15m"] = _frame([
        _bar(exit_ms - 900_000, 100.5, atr=1.0),
        _bar(exit_ms, 100.5, atr=1.0),
    ], 900_000)
    frame_1m.attrs["lobster_dual_track_entry"] = {
        "valid": True, "side": "LONG", "entry_track": "BREAKOUT",
        "kc_middle": 100.7, "kc_upper": 105.0, "kc_lower": 95.0, "atr": 1.0,
    }
    state = SimpleNamespace(
        last_closed_side=Side.SHORT,
        last_exit_candle_ts=exit_ms,
        last_closed_timestamp_ms=exit_ms,
        last_exit_5m_bar_ms=exit_ms,
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )

    allowed, reason, details = evaluate_post_exit_5m_reentry_gate(
        state_machine=state, target_side="LONG", symbol="LOBSTER/USDT", quote=101.2, frame_1m=frame_1m,
        frame_5m=frame_1m.attrs["df_5m"], frame_15m=frame_1m.attrs["df_15m"],
        current_1m_bar_ms=exit_ms + 60_000,
        signal_bar_ms=exit_ms + 60_000,
    )

    assert allowed
    assert reason == "PERMIT_LOBSTER_5M_STATE_FLIP"
    assert details["lobster_5m_state"]["direction"] == "UP"


@pytest.mark.parametrize("side", ["SHORT", "LONG"])
def test_lobster_same_side_reentry_after_cooldown_ignores_stale_native_5m_shape(side):
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate
    from core.config import REENTRY_COOLDOWN_BARS

    exit_ms = 1_800_000_000_000
    latest_ms = exit_ms + (REENTRY_COOLDOWN_BARS + 1) * 60_000
    rows = [
        _bar(stamp, 100.0, close=100.0)
        for stamp in range(exit_ms, latest_ms + 1, 60_000)
    ]
    frame = _frame(rows, 60_000)
    # A green/inconclusive last native 5m candle used to veto this continuation.
    frame.attrs["df_5m"] = _frame([
        _bar(exit_ms, 100.0, close=100.2),
        _bar(exit_ms + 300_000, 100.1, close=100.3),
    ], 300_000)
    state = SimpleNamespace(
        last_closed_side=Side(side),
        last_exit_candle_ts=exit_ms,
        last_closed_timestamp_ms=exit_ms,
        last_exit_5m_bar_ms=exit_ms,
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )

    allowed, reason, details = evaluate_post_exit_5m_reentry_gate(
        state_machine=state, target_side=side, symbol="LOBSTER/USDT",
        quote=99.0 if side == "SHORT" else 101.0, frame_1m=frame,
        current_1m_bar_ms=latest_ms, signal_bar_ms=latest_ms,
    )
    assert allowed
    assert reason == "PERMIT_POST_EXIT_SAME_SIDE_REENTRY"
    assert details["lobster_entry_intent_prevalidated"] is True


@pytest.mark.parametrize("side", ["SHORT", "LONG"])
def test_lobster_same_side_reentry_observes_cooldown(side):
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate

    exit_ms = 1_800_000_000_000
    latest_ms = exit_ms + 60_000
    frame = _frame([
        _bar(exit_ms, 100.0), _bar(latest_ms, 100.0),
    ], 60_000)
    state = SimpleNamespace(
        last_closed_side=Side(side), last_exit_candle_ts=exit_ms,
        last_closed_timestamp_ms=exit_ms, last_exit_5m_bar_ms=exit_ms,
        last_closed_reason="EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )
    allowed, reason, details = evaluate_post_exit_5m_reentry_gate(
        state_machine=state, target_side=side, symbol="龍蝦/USDT",
        quote=99.0 if side == "SHORT" else 101.0, frame_1m=frame,
        current_1m_bar_ms=latest_ms, signal_bar_ms=latest_ms,
    )
    assert not allowed
    assert reason == "BLOCKED_LOBSTER_SAME_SIDE_REENTRY_COOLDOWN"
    assert details["bars_after_exit"] == 1


@pytest.mark.parametrize(
    "side,mids",
    [
        (Side.LONG, [99.0, 100.0, 99.0]),
        (Side.LONG, [99.0, 100.0, 101.0]),
        (Side.LONG, [100.0, 100.0, 100.0]),
        (Side.SHORT, [101.0, 100.0, 101.0]),
        (Side.SHORT, [101.0, 100.0, 99.0]),
        (Side.SHORT, [100.0, 100.0, 100.0]),
    ],
)
def test_lobster_active_exit_does_not_use_5m_midline_turn(
    side, mids, monkeypatch,
):
    import core.config
    from core.models.trading_types import IntentType
    from core.services.symbol_runner import _lobster_5m_position_policy_intent
    monkeypatch.setattr(core.config, "PORT", 8006)
    base = (1_700_000_000_000 // 300_000) * 300_000
    frame_1m = _frame([_bar(base, 100.0)], 60_000)
    frame_1m.attrs["df_5m"] = _frame([
        _bar(
            base - 300_000 + i * 300_000,
            mid,
            close=(
                mid - 0.5 if (side == Side.LONG and i == 2)
                else mid + 0.5 if (side == Side.SHORT and i == 2)
                else mid
            ),
        )
        for i, mid in enumerate(mids)
    ], 300_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=10.0,
        open_timestamp_ms=base, stop_loss_price=0.0,
        extra={"partial_tp_done": False},
    )
    intent = SimpleNamespace(is_close=False, reason="", intent_type=IntentType.NONE)

    active, result = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "龙虾/USDT", position, frame_1m, 100.0,
        intent, False,
    )

    assert active
    assert not result.is_close
    assert result.intent_type == IntentType.NONE


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_lobster_exit_requires_1m_atr_data_not_mapped_midline(side, monkeypatch):
    import core.config
    from core.models.trading_types import IntentType
    from core.services.symbol_runner import _lobster_5m_position_policy_intent
    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_700_000_000_000
    frame = _frame([
        {**_bar(base - 60_000, 100.0), "mapped_5m_kc_middle": 100.2},
        {**_bar(base, 100.0), "mapped_5m_kc_middle": 100.0},
    ], 60_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100, qty=1,
        open_timestamp_ms=base + 1_000, stop_loss_price=0, extra={},
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", position, frame, 100,
        SimpleNamespace(is_close=False, reason="", intent_type=IntentType.NONE), False,
    )
    assert active and not intent.is_close


@pytest.mark.parametrize("side,previous,current", [
    (Side.LONG, 100.1, 100.0), (Side.SHORT, 100.0, 100.1),
])
def test_lobster_exit_ignores_unclosed_mapped_sample(side, previous, current, monkeypatch):
    import core.config
    from core.models.trading_types import IntentType
    from core.services.symbol_runner import _lobster_5m_position_policy_intent
    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_700_000_000_000
    frame = _frame([
        {**_bar(base, 100.0), "mapped_5m_kc_middle": previous},
        {**_bar(base + 60_000, 100.0), "mapped_5m_kc_middle": current,
         "is_closed": False},
    ], 60_000)
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100, qty=1,
        open_timestamp_ms=base - 120_000, stop_loss_price=0, extra={},
    )
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", position, frame, 100,
        SimpleNamespace(is_close=False, reason="", intent_type=IntentType.NONE), False,
    )
    assert active and intent.intent_type == IntentType.NONE


@pytest.mark.parametrize(
    "side,initial_stop,breakeven_stop",
    [(Side.LONG, 95.0, 99.9), (Side.SHORT, 105.0, 100.1)],
)
def test_lobster_policy_clears_legacy_partial_without_reintroducing_disabled_stops(
    side, initial_stop, breakeven_stop, monkeypatch,
):
    import core.config
    from core.models.trading_types import IntentType
    from core.services.symbol_runner import _lobster_5m_position_policy_intent
    monkeypatch.setattr(core.config, "PORT", 8006)
    mids = [100.0, 101.0] if side == Side.LONG else [101.0, 100.0]
    frame_5m = _frame([_bar(300_000, mids[0]), _bar(600_000, mids[1])], 300_000)
    frame = _frame([_bar(660_000, 100.0)], 60_000)
    frame.attrs["df_5m"] = frame_5m
    position = SimpleNamespace(
        is_active=True, side=side, entry_price=100.0, qty=10.0,
        stop_loss_price=breakeven_stop,
        extra={"partial_tp_done": True, "initial_sl": initial_stop,
               "partial_tp_breakeven_stop": breakeven_stop},
    )
    account_position = {"symbol": "龙虾/USDT", "sl": breakeven_stop}
    account = SimpleNamespace(
        positions={"龙虾/USDT": account_position}, save_count=0,
        save_state=lambda: setattr(account, "save_count", account.save_count + 1),
    )
    state_machine = SimpleNamespace(save_count=0)
    state_machine.save = lambda: setattr(state_machine, "save_count", state_machine.save_count + 1)
    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(account=account), "龙虾/USDT", position, frame, 100.0,
        SimpleNamespace(is_close=False, reason="", intent_type=IntentType.NONE),
        True, state_machine,
    )
    assert active and intent.intent_type == IntentType.NONE
    assert "partial_tp_done" not in position.extra
    assert position.stop_loss_price == 0.0
    assert account_position["sl"] == 0.0
    assert account.save_count == 1 and state_machine.save_count == 1


@pytest.mark.parametrize(
    "side,mids",
    [
        ("LONG", [99.0, 100.0, 101.0]),
        ("LONG", [99.0, 100.0, 99.0]),
        ("SHORT", [101.0, 100.0, 99.0]),
        ("SHORT", [101.0, 100.0, 101.0]),
    ],
)
def test_lobster_final_close_authority_rejects_legacy_5m_exit_reason(
    side, mids, monkeypatch,
):
    import core.config
    from core.services.lobster_5m_policy import lobster_close_authority_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    start = (1_800_000_000_000 // 300_000) * 300_000
    frame = _frame([_bar(start, 100.0)], 60_000)
    frame_5m = _frame([
        _bar(
            start - 300_000 + i * 300_000,
            mid,
            close=(
                mid - 0.5 if (side == "LONG" and i == 2)
                else mid + 0.5 if (side == "SHORT" and i == 2)
                else mid
            ),
        )
        for i, mid in enumerate(mids)
    ], 300_000)
    position = {"side": side, "open_timestamp_ms": start}

    problem = lobster_close_authority_problem(
        "龙虾/USDT", side, "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
        frame, frame_5m, position=position,
    )

    assert problem is not None


def test_lobster_final_close_authority_blocks_other_automatic_exits_and_keeps_hard_stop():
    from core.services.lobster_5m_policy import lobster_close_authority_problem

    assert lobster_close_authority_problem(
        "龙虾/USDT", "LONG", "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT",
        None,
    ) == "BLOCKED_LOBSTER_CLOSE_REQUIRES_CLOSED_HTF_STRUCTURE"
    assert lobster_close_authority_problem(
        "龙虾/USDT", "LONG", "EXIT_INITIAL_ATR_HARD_STOP", None,
        position={"symbol": "龙虾/USDT", "side": "LONG", "entry_price": 100.0},
        current_price=98.0,
    ) is None


def test_execution_close_boundary_blocks_mtf_cycle_exit_for_lobster(monkeypatch):
    import asyncio
    import core.config
    from core.services.execution_manager import ExecutionManager

    monkeypatch.setattr(core.config, "PORT", 8006)
    symbol = "龙虾/USDT"
    account = SimpleNamespace(
        positions={symbol: {"side": "LONG", "open_timestamp_ms": 1_800_000_000_000}},
        position_meta={}, closing_lock=set(), _channel_exit_frames={},
    )

    closed = asyncio.run(ExecutionManager.close_position(
        account, symbol, 100.0, "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT",
    ))

    assert closed is False
    assert account.positions[symbol]["side"] == "LONG"
