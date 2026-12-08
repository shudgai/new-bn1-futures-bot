import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest


def _frame(rows, timeframe_ms):
    frame = pd.DataFrame(rows)
    frame.attrs.update({
        "timeframe_ms": timeframe_ms,
        "is_closed_only": True,
        "trusted_closed": True,
    })
    return frame


def _bar(timestamp, middle, *, is_closed=True):
    return {
        "timestamp": timestamp,
        "open": middle,
        "high": middle + 1.0,
        "low": middle - 1.0,
        "close": middle,
        "kc_middle": middle,
        "kc_upper": middle + 2.0,
        "kc_lower": middle - 2.0,
        "atr": 1.0,
        "is_closed": is_closed,
    }


@pytest.mark.parametrize(
    "mids,direction",
    [
        ([100.0, 101.0], "UP"),
        ([101.0, 100.0], "DOWN"),
        ([100.0, 100.0], "FLAT"),
    ],
)
def test_native_5m_state_matches_closed_midline_direction(mids, direction):
    from core.services.lobster_5m_policy import lobster_native_5m_kc_state

    start = 1_800_000_000_000
    frame = _frame(
        [_bar(start + index * 300_000, middle) for index, middle in enumerate(mids)],
        300_000,
    )

    assert lobster_native_5m_kc_state(frame)["direction"] == direction


def test_default_symbol_scope_is_lobster_only(monkeypatch):
    import core.config

    assert "龙虾/USDT" in core.config.DEFAULT_SYMBOLS
    assert all(symbol == "龙虾/USDT" for symbol in core.config.DEFAULT_SYMBOLS)
    assert core.config.SYMBOL_CANDIDATE_POOL == ["龙虾/USDT"]


@pytest.mark.parametrize(
    "mids,expected_side",
    [
        ([101.0, 100.0, 101.0], "LONG"),
        ([99.0, 100.0, 99.0], "SHORT"),
        ([100.0, 101.0, 102.0], None),
    ],
)
def test_lobster_entry_requires_confirmed_kc_turn(monkeypatch, mids, expected_side):
    import core.config
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider
    from core.services.lobster_5m_policy import evaluate_lobster_5m_trend_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {
            "15m_big_trend": "RANGE",
            "15m_kc_trend": "RANGE",
        }),
    )
    start = 1_800_000_000_000
    frame_5m = _frame(
        [_bar(start + i * 300_000, middle) for i, middle in enumerate(mids)],
        300_000,
    )
    frame_15m = _frame([_bar(start, 100.0)], 900_000)
    side, reason, _ = evaluate_lobster_5m_trend_entry(
        frame_5m, frame_15m, 100.5, quote_timestamp=time.time(),
    )
    if expected_side is None:
        assert side is None
        assert reason == "BLOCKED_LOBSTER_5M_KC_TURN_NOT_CONFIRMED"
    else:
        assert side == expected_side


def test_entry_authority_uses_5m_state_and_15m_filter_not_1m_signal(monkeypatch):
    import core.config
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider
    from core.services.lobster_5m_policy import evaluate_lobster_5m_trend_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {
            "15m_big_trend": "RANGE",
            "15m_kc_trend": "RANGE",
        }),
    )
    start = 1_800_000_000_000
    frame_5m = _frame([
        _bar(start, 101.0),
        _bar(start + 300_000, 100.0),
        _bar(start + 600_000, 101.0),
    ], 300_000)
    frame_15m = _frame([_bar(start, 100.0)], 900_000)

    side, reason, evidence = evaluate_lobster_5m_trend_entry(
        frame_5m, frame_15m, 100.5, quote_timestamp=time.time(),
    )

    assert side == "LONG"
    assert reason == "LOBSTER_5M_KC_STATE_UP_LONG"
    assert evidence["bar_id"] == start + 600_000


def test_htf_label_and_entry_gate_share_native_5m_direction(monkeypatch):
    import core.config
    from core.gates.htf_regime_gate import (
        classify_htf_three_state,
        evaluate_htf_regime_entry_gate,
    )
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {
            "15m_big_trend": "RANGE",
            "15m_kc_trend": "RANGE",
        }),
    )
    start = 1_800_000_000_000
    frame_5m = _frame([
        _bar(start, 101.0),
        _bar(start + 300_000, 100.0),
        _bar(start + 600_000, 101.0),
    ], 300_000)
    frame_15m = _frame([_bar(start, 100.0)], 900_000)
    frame_1m = _frame([_bar(start, 100.0)], 60_000)
    frame_1m.attrs["df_5m"] = frame_5m
    frame_1m.attrs["df_15m"] = frame_15m

    state, reason, label_evidence = classify_htf_three_state(
        frame_15m, frame_5m, frame_1m, symbol="LOBSTER/USDT",
    )
    allowed, entry_reason, entry_evidence = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, 100.5,
        symbol="LOBSTER/USDT", current_price_timestamp=time.time(),
    )

    assert state == "BULLISH"
    assert reason == "LOBSTER_5M_KC_STATE_UP"
    assert label_evidence["bar_id"] == entry_evidence["lobster_5m_state"]["bar_id"]
    assert allowed
    assert entry_reason == "LOBSTER_5M_KC_STATE_UP_LONG"


def test_account_entry_authority_rejects_legacy_dual_track_metadata():
    from core.services.lobster_5m_policy import lobster_5m_state_entry_authorized

    assert lobster_5m_state_entry_authorized({
        "lobster_5m_state_entry": {
            "valid": True, "side": "LONG", "direction": "UP", "bar_id": 300_000,
        },
    }, "LONG")
    assert not lobster_5m_state_entry_authorized({
        "lobster_dual_track_entry": {
            "valid": True, "side": "LONG", "direction": "UP", "bar_id": 300_000,
        },
    }, "LONG")
    assert not lobster_5m_state_entry_authorized({
        "lobster_5m_state_entry": {
            "valid": True, "side": "SHORT", "direction": "DOWN", "bar_id": 300_000,
        },
    }, "LONG")
    assert not lobster_5m_state_entry_authorized({
        "lobster_5m_state_entry": {
            "valid": True, "side": "", "direction": "DOWN", "bar_id": 300_000,
        },
    }, "")


def test_level_trigger_retries_each_new_5m_close_until_15m_gate_allows(monkeypatch):
    import core.config
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider
    from core.models.trading_types import IntentType, TradeIntent
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    macro = {"direction": "DOWN"}
    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {
            "15m_big_trend": macro["direction"],
            "15m_kc_trend": macro["direction"],
        }),
    )
    start = 1_800_000_000_000
    frame_5m = _frame([
        _bar(start, 101.0),
        _bar(start + 300_000, 100.0),
        _bar(start + 600_000, 101.0),
    ], 300_000)
    frame_15m = _frame([_bar(start, 100.0)], 900_000)
    frame_1m = _frame([_bar(start, 100.0)], 60_000)
    frame_1m.attrs["df_5m"] = frame_5m
    frame_1m.attrs["df_15m"] = frame_15m
    state = SimpleNamespace(
        last_lobster_5m_decision_bar_ms=0,
        cooldown_remaining_bars=0,
        save=lambda: None,
    )
    engine = SimpleNamespace(account=SimpleNamespace())
    no_intent = TradeIntent(IntentType.NONE, symbol="LOBSTER/USDT")

    active, blocked = _lobster_5m_position_policy_intent(
        engine, "LOBSTER/USDT", None, frame_1m, 100.5, no_intent,
        True, state_machine=state, quote_timestamp=time.time(),
    )
    assert active
    assert not blocked.is_open
    assert blocked.reason == "BLOCKED_LOBSTER_15M_STRONG_OPPOSITE"
    assert state.cooldown_remaining_bars == 0

    macro["direction"] = "RANGE"
    next_frame_5m = _frame([
        _bar(start, 101.0),
        _bar(start + 300_000, 100.0),
        _bar(start + 600_000, 102.0),
    ], 300_000)
    frame_1m.attrs["df_5m"] = next_frame_5m
    active, opened = _lobster_5m_position_policy_intent(
        engine, "LOBSTER/USDT", None, frame_1m, 101.5, no_intent,
        True, state_machine=state, quote_timestamp=time.time(),
    )
    assert active
    assert opened.intent_type == IntentType.OPEN_LONG
    assert opened.extra["lobster_5m_state_entry"]["bar_id"] == start + 600_000


@pytest.mark.parametrize("side,mids", [
    ("LONG", [103.0, 104.0, 103.0]),
    ("SHORT", [103.0, 102.0, 103.0]),
])
def test_lobster_midline_turn_closes_and_allows_reverse_setup(side, mids):
    from core.services.lobster_5m_policy import evaluate_lobster_5m_trend_exit

    start = 1_800_000_000_000
    frame_5m = _frame(
        [_bar(start + i * 300_000, middle) for i, middle in enumerate(mids)],
        300_000,
    )
    position = {
        "side": side,
        "open_timestamp_ms": start,
        "lobster_5m_state_entry": {"bar_id": start, "valid": True},
    }
    should_exit, reason, evidence = evaluate_lobster_5m_trend_exit(
        frame_5m, side, position,
    )
    assert should_exit
    assert reason == "EXIT_BY_HTF_5M_MIDLINE_REVERSAL"
    assert evidence["kc_middle_turn_confirmed"] is True


@pytest.mark.parametrize("side,outer_turn", [
    ("LONG", "PEAK"),
    ("SHORT", "VALLEY"),
])
def test_lobster_close_only_on_confirmed_outer_kc_turn(side, outer_turn):
    from core.services.lobster_5m_policy import evaluate_lobster_outer_kc_pivot_exit

    start = 1_800_000_000_000
    rows = []
    if side == "LONG":
        bars = [
            (100.0, 100.5, 99.8, 100.2),
            (100.8, 103.0, 100.5, 102.5),
            (102.0, 102.2, 100.8, 101.0),
        ]
    else:
        bars = [
            (100.0, 100.2, 99.5, 99.8),
            (99.5, 100.0, 97.0, 97.5),
            (98.0, 99.2, 97.8, 99.0),
        ]
    for i, (opened, high, low, close) in enumerate(bars):
        ma3 = (
            [99.5, 101.5, 100.5][i]
            if side == "LONG"
            else [100.5, 99.0, 99.5][i]
        )
        rows.append({
            "timestamp": start + i * 60_000,
            "open": opened,
            "high": high,
            "low": low,
            "close": close,
            "kc_middle": 100.0,
            "kc_upper": 101.5,
            "kc_lower": 98.5,
            "ma5": 100.0,
            "ma3": ma3,
            "atr": 1.0,
            "is_closed": True,
        })
    frame = _frame(rows, 60_000)
    position = {"side": side, "open_timestamp_ms": start}
    ok, reason, evidence = evaluate_lobster_outer_kc_pivot_exit(
        frame, pd.DataFrame(), side, position,
    )
    assert ok
    assert ("PEAK" if side == "LONG" else "VALLEY") in reason


def test_trend_exit_waits_until_a_closed_5m_bar_after_entry_signal():
    from core.services.lobster_5m_policy import evaluate_lobster_5m_trend_exit

    start = 1_800_000_000_000
    entry_bar_id = start + 300_000
    position = {
        "side": "LONG",
        "open_timestamp_ms": entry_bar_id + 1_000,
        "lobster_5m_state_entry": {"bar_id": entry_bar_id, "valid": True},
    }
    entry_bar = _frame([
        _bar(start, 100.0),
        _bar(entry_bar_id, 101.0),
    ], 300_000)
    should_exit, reason, evidence = evaluate_lobster_5m_trend_exit(
        entry_bar, "LONG", position,
    )
    assert not should_exit
    assert reason == "LOBSTER_5M_ENTRY_BAR_LOCK"
    assert evidence["bar_id"] == entry_bar_id
    assert evidence["entry_bar_id"] == entry_bar_id

    next_closed_bar = _frame([
        _bar(start, 100.0),
        _bar(entry_bar_id, 101.0),
        _bar(entry_bar_id + 300_000, 100.0),
    ], 300_000)
    should_exit, reason, evidence = evaluate_lobster_5m_trend_exit(
        next_closed_bar, "LONG", position,
    )
    assert should_exit
    assert reason == "EXIT_BY_HTF_5M_MIDLINE_REVERSAL"
    assert evidence["bar_id"] == entry_bar_id + 300_000


def test_legacy_execution_pipeline_is_blocked_for_lobster_8006(monkeypatch):
    import core.config
    from core.services.execution_manager import ExecutionManager

    monkeypatch.setattr(core.config, "PORT", 8006)
    result = asyncio.run(ExecutionManager.process_symbol_pipeline(
        symbol="龙虾/USDT",
        engine_or_account=SimpleNamespace(),
    ))
    assert result["status"] == "BLOCKED_LEGACY_LOBSTER_PIPELINE"


def test_rejected_lobster_entry_clears_paper_in_progress_flags():
    from core.symbol_aliases import to_canonical_display_symbol
    from core.services.symbol_runner import _clear_lobster_entry_progress

    key = to_canonical_display_symbol("LOBSTER/USDT")
    engine = SimpleNamespace(
        _paper_entry_in_progress={key},
        _step4_entry_in_progress={key},
        account=SimpleNamespace(
            _paper_entry_in_progress={key},
            _step4_entry_in_progress={key},
        ),
    )

    _clear_lobster_entry_progress(engine, "LOBSTER/USDT")

    assert engine._paper_entry_in_progress == set()
    assert engine._step4_entry_in_progress == set()
    assert engine.account._paper_entry_in_progress == set()
    assert engine.account._step4_entry_in_progress == set()


def _isolate_engine_account(monkeypatch, tmp_path):
    import core.config
    import core.testnet_account

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(
        core.testnet_account, "STATE_FILE", str(tmp_path / "testnet_account.json"),
    )


@pytest.mark.parametrize("method_name", ["structured", "dual_tf"])
def test_engine_legacy_entry_methods_cannot_bypass_lobster_state_machine(
    monkeypatch, tmp_path, method_name,
):
    _isolate_engine_account(monkeypatch, tmp_path)
    import core.engine as engine_module

    monkeypatch.setattr(engine_module, "log_entry_gate", lambda *_args, **_kwargs: None)
    engine = SimpleNamespace(
        account=SimpleNamespace(log=lambda *_args, **_kwargs: None),
    )

    if method_name == "structured":
        result = asyncio.run(engine_module.TradingEngine._place_structured_entry_locked(
            engine, "LOBSTER/USDT", {"side": "LONG"}, 100.0,
        ))
    else:
        result = asyncio.run(engine_module.TradingEngine.execute_dual_tf_entry(
            engine, "LOBSTER/USDT", pd.DataFrame(), 100.0, "LONG", "legacy",
        ))

    assert result is False


def test_lobster_quote_exit_never_falls_through_to_generic_profit_locks(
    monkeypatch, tmp_path,
):
    _isolate_engine_account(monkeypatch, tmp_path)
    import core.services.exits.peak_trailing_exit as peak_exit
    import core.engine as engine_module

    monkeypatch.setattr(
        peak_exit, "evaluate_peak_trailing",
        lambda *_args, **_kwargs: pytest.fail("generic 1m profit lock must not run"),
    )
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "entry_atr": 1.0,
        "entry_mode": "WILD_SWING",
    }
    engine = SimpleNamespace(
        account=SimpleNamespace(
            positions={"LOBSTER/USDT": position},
            _macro_trend_frame_5m={},
            position_meta={},
        ),
        _step4_state_machines={},
        _channel_exit_frames={},
    )

    result = asyncio.run(engine_module.TradingEngine._instant_quote_exit(
        engine, "LOBSTER/USDT", 101.0,
    ))

    assert result is False


@pytest.mark.parametrize(
    "reason,expected_veto",
    [
        ("EXIT_BY_HTF_5M_MIDLINE_REVERSAL", True),
        ("EXIT_INITIAL_ATR_HARD_STOP", False),
    ],
)
def test_entry_5m_bar_lock_blocks_normal_exit_but_not_hard_stop(
    monkeypatch, reason, expected_veto,
):
    import core.config
    import core.services.exits.entry_candle_exit_lock as entry_lock
    import core.services.symbol_runner as runner

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(entry_lock, "is_entry_macro_candle_exit_locked", lambda *_args: True)
    position = {
        "side": "LONG",
        "open_timestamp_ms": 1_800_000_000_000,
        "stop_loss_price": 99.0,
    }
    engine = SimpleNamespace(
        account=SimpleNamespace(positions={"LOBSTER/USDT": position}),
        tickers={"LOBSTER/USDT": 98.0},
    )

    assert runner._step4_close_pivot_veto(
        engine, "LOBSTER/USDT", pd.DataFrame(), reason, "LONG",
        position=position,
    ) is expected_veto


def test_order_gateway_requires_native_5m_authority_for_lobster(monkeypatch):
    import core.config
    import core.gateway.order_gateway as gateway_module
    from core.gateway.order_gateway import OrderGateway
    from core.models.trading_types import IntentType, Side, TradeIntent

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(gateway_module, "CLOSE_ONLY_MODE", False)
    intent = TradeIntent(
        intent_type=IntentType.OPEN_LONG,
        symbol="LOBSTER/USDT",
        side=Side.LONG,
        price=100.0,
        amount_usdt=100.0,
        reason="legacy 1m entry",
        extra={},
    )

    result = asyncio.run(OrderGateway().execute_intent(
        intent, current_price=100.0,
    ))

    assert not result.success
    assert result.message == "BLOCKED_LOBSTER_5M_KC_STATE_UNAVAILABLE"


def test_lobster_runner_skips_legacy_execution_and_wait_submitters(monkeypatch):
    import core.config
    import core.services.symbol_runner as runner
    from core.services.execution_manager import ExecutionManager

    monkeypatch.setattr(core.config, "PORT", 8006)
    start = 1_800_000_000_000
    frame_1m = _frame([_bar(start, 100.0)], 60_000)
    frame_5m = _frame([_bar(start, 100.0)], 300_000)
    frame_15m = _frame([_bar(start, 100.0)], 900_000)
    engine = SimpleNamespace(
        account=SimpleNamespace(
            positions={},
            position_meta={},
            _macro_trend_frame_5m={},
            _macro_trend_frame_15m={},
        ),
        strategy=SimpleNamespace(compute_indicators=lambda frame: frame),
        fetch_klines=AsyncMock(side_effect=lambda _symbol, timeframe, **_kwargs: {
            "5m": frame_5m.copy(),
            "15m": frame_15m.copy(),
        }[timeframe]),
    )
    legacy_pipeline = AsyncMock()
    wait_submitter = AsyncMock(return_value=False)
    step4 = AsyncMock()
    monkeypatch.setattr(ExecutionManager, "process_symbol_pipeline", legacy_pipeline)
    monkeypatch.setattr(runner, "_run_wait_authorities", wait_submitter)
    monkeypatch.setattr(runner, "_run_step4_dry_run_pipeline", step4)
    monkeypatch.setattr(
        "core.services.mapped_5m_kc.rolling_mapped_5m_kc_midline",
        lambda *_args: [],
    )
    monkeypatch.setattr(
        "core.gates.htf_trend_lock.summarize_htf_frames",
        lambda *_args: {},
    )

    asyncio.run(runner._process_wild_swing_symbol(
        engine, "LOBSTER/USDT", frame_1m, 100.0, False, False,
    ))

    legacy_pipeline.assert_not_awaited()
    wait_submitter.assert_not_awaited()
    step4.assert_awaited_once()
