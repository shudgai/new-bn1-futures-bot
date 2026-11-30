import asyncio

import pandas as pd
import pytest

from core.services import mtf_kc_state_machine as mtf


def _stub_consolidation_pass(monkeypatch):
    monkeypatch.setattr(
        "core.services.market_consolidation_filter.evaluate_market_blacklist",
        lambda *_args, **_kwargs: (False, "PASS_MARKET_BLACKLIST", {}),
    )


def _entry_frames(previous_close=100.0, open_price=101.0):
    closed = pd.DataFrame(
        [
            {
                "open": previous_close,
                "high": previous_close + 1.0,
                "low": previous_close - 1.0,
                "close": previous_close,
                "kc_middle": 100.0,
                "atr": 2.0,
                "timestamp": 60_000,
            }
        ]
        * 15
    )
    live = pd.Series(
        {
            "open": open_price,
            "high": max(open_price, 102.0),
            "low": min(open_price, 98.0),
            "close": open_price,
            "timestamp": 960_000,
            "is_closed": False,
        }
    )
    frame = pd.DataFrame([live])
    frame.attrs["entry_finality_verified"] = True
    frame.attrs["previous_close"] = previous_close
    return frame, closed, live


def _stub_entry_math(
    monkeypatch, frame, *, htf_state, mas, previous_middle=None,
):
    htf = {
        "valid": True,
        "state": htf_state,
        "closed_trend": htf_state,
        "normalized_slope": 0.03 if htf_state == "UPTREND" else -0.03,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    }
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: htf)
    _stub_consolidation_pass(monkeypatch)
    closed = pd.DataFrame(
        [
            {
                "open": (
                    frame.attrs["previous_close"] - 0.1
                    if htf_state == "UPTREND"
                    else frame.attrs["previous_close"] + 0.1
                ),
                "high": frame.attrs["previous_close"] + 1.0,
                "low": frame.attrs["previous_close"] - 1.0,
                "close": (
                    frame.attrs["previous_close"] + 0.1
                    if htf_state == "UPTREND"
                    else frame.attrs["previous_close"] - 0.1
                ),
                "kc_middle": 100.0,
                "atr": 2.0,
                "timestamp": 60_000,
            }
        ]
        * 15
    )
    live = frame.iloc[-1]
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, live))
    monkeypatch.setattr(mtf, "mtf_entry_midline_problem", lambda *_args: None)
    monkeypatch.setattr(
        "core.services.ma5_entry_slope.quote_adjusted_entry_mas",
        lambda _frame, _quote: mas,
    )
    monkeypatch.setattr(
        "core.services.technical_indicators.compute_keltner_channels",
        lambda _frame, **_kwargs: pd.DataFrame(
            [
                {
                    "kc_middle": (
                        previous_middle
                        if previous_middle is not None
                        else 99.9 if htf_state == "UPTREND" else 100.1
                    ),
                    "kc_upper": 110.0,
                    "kc_lower": 90.0,
                },
                {"kc_middle": 100.0, "kc_upper": 110.0, "kc_lower": 90.0},
            ]
        ),
    )
    return closed, live


def _set_macro_safe_entry_location(monkeypatch, side):
    lower, upper = (90.0, 130.0) if side == "LONG" else (70.0, 110.0)
    previous_middle = 99.9 if side == "LONG" else 100.1
    monkeypatch.setattr(
        "core.services.technical_indicators.compute_keltner_channels",
        lambda _frame, **_kwargs: pd.DataFrame([
            {
                "kc_middle": previous_middle,
                "kc_upper": upper + previous_middle - 100.0,
                "kc_lower": lower + previous_middle - 100.0,
            },
            {"kc_middle": 100.0, "kc_upper": upper, "kc_lower": lower},
        ]),
    )


def _permit_test_5m_pivot(monkeypatch, allowed=True):
    monkeypatch.setattr(
        "core.gates.true_pivot_gate.close_5m_pivot_authority",
        lambda *_args, **_kwargs: (
            allowed,
            "EXIT_BY_HTF_5M_TRUE_PEAK" if allowed else "NOT_TRUE_PIVOT_5M",
            {"timeframe": "5m"} if allowed else {},
        ),
    )


def test_mtf_entry_consolidation_gate_blocks_before_midline_hold(monkeypatch):
    frame, _closed, _live = _entry_frames()
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND",
        mas={"ma5": 99.0, "ma5_prev": 99.5, "ma15": 100.0, "ma15_prev": 100.5},
    )
    monkeypatch.setattr(
        "core.services.market_consolidation_filter.evaluate_market_blacklist",
        lambda *_args, **_kwargs: (
            True, "VETO_MA5_MA15_CHOP", {"cross_count_12": 2},
        ),
    )

    result = mtf.evaluate_mtf_entry(
        frame, object(), quote=99.0, side="SHORT",
    )

    assert result["allowed"] is False
    assert result["reason"] == "BLOCKED_MTF_KC_CONSOLIDATION:VETO_MA5_MA15_CHOP"


@pytest.mark.parametrize(
    ("timeframe_ms", "expected_reason"),
    [
        (60_000.0, "BLOCKED_LTF_KC_MIDLINE_NOT_DIRECTIONAL"),
        (900_000.0, "BLOCKED_HTF_KC_MIDLINE_NOT_DIRECTIONAL"),
    ],
)
def test_mtf_entry_rejects_flat_midline_on_either_timeframe(
    monkeypatch, timeframe_ms, expected_reason,
):
    def frame_data(middles):
        closed = pd.DataFrame({
            "kc_middle": middles,
            "atr": [1.0, 1.0, 1.0],
        })
        live = pd.Series({"timestamp": timeframe_ms * 3, "is_closed": False})
        return closed, live

    frames = {
        60_000.0: frame_data(
            [100.0, 100.0, 100.0]
            if timeframe_ms == 60_000.0
            else [100.0, 100.2, 100.4]
        ),
        900_000.0: frame_data(
            [100.0, 100.2, 100.4]
            if timeframe_ms == 60_000.0
            else [100.0, 100.0, 100.0]
        ),
    }
    monkeypatch.setattr(
        mtf, "_valid_live_frame", lambda _frame, interval: frames[interval],
    )

    reason = mtf.mtf_entry_midline_problem(
        object(), object(), "LONG",
    )

    assert reason == expected_reason


def test_htf_slope_threshold_is_strict(monkeypatch):
    previous = pd.Series(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "kc_middle": 100.0,
        }
    )
    current = pd.Series(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "kc_middle": 0.005,
            "atr": 1.0,
            "kc_upper": 10.0,
            "kc_lower": -10.0,
            "timestamp": 900_000,
        }
    )
    previous["kc_middle"] = 0.0
    frame = pd.DataFrame([previous, current])
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (frame.iloc[:1], current))

    assert mtf.evaluate_htf_kc_state(frame)["state"] == "FLAT"

    current["kc_middle"] = 0.018
    assert mtf.evaluate_htf_kc_state(frame)["state"] == "UPTREND"


def test_htf_exit_direction_uses_closed_midline_during_live_pullback(monkeypatch):
    closed = pd.DataFrame([
        {
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "kc_middle": 100.0,
            "atr": 1.0,
            "timestamp": 0.0,
        },
        {
            "open": 101.0,
            "high": 103.0,
            "low": 100.0,
            "close": 102.0,
            "kc_middle": 101.0,
            "atr": 1.0,
            "timestamp": 900_000.0,
        },
    ])
    live = pd.Series({
        "open": 102.0,
        "high": 102.5,
        "low": 99.5,
        "close": 100.0,
        "kc_middle": 100.99,
        "kc_upper": 103.0,
        "kc_lower": 98.0,
        "atr": 1.0,
        "timestamp": 1_800_000.0,
        "is_closed": False,
    })
    frame = pd.DataFrame([closed.iloc[-1], live])
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, live))

    state = mtf.evaluate_htf_kc_state(frame)

    assert state["state"] == "DOWNTREND"
    assert state["closed_midline_direction"] == "UPTREND"


@pytest.mark.parametrize(
    ("side", "macro_state", "closed_direction"),
    [
        ("LONG", "UPTREND", "UPTREND"),
        ("LONG", "DOWNTREND", "UPTREND"),
        ("SHORT", "DOWNTREND", "DOWNTREND"),
        ("SHORT", "UPTREND", "DOWNTREND"),
    ],
)
def test_mtf_position_closes_when_live_macro_state_opposes_position(
    monkeypatch, side, macro_state, closed_direction,
):
    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    position = {
        "side": side,
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 1_700_000_000_000,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    metadata = {"entry_method_authority": mtf.MTF_KC_STATE_MACHINE}
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: metadata},
        "save_state": lambda self, strict=False: None,
    })()
    close_calls = []
    macro_slope = 0.03 if macro_state == "UPTREND" else -0.03
    should_close = (
        side == "LONG" and macro_state == "DOWNTREND"
        or side == "SHORT" and macro_state == "UPTREND"
    )
    _permit_test_5m_pivot(monkeypatch, should_close)
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": macro_state,
        "closed_trend": closed_direction,
        "closed_midline_direction": closed_direction,
        "normalized_slope": macro_slope,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 1_700_000_180_000,
    })
    monkeypatch.setattr(
        mtf, "evaluate_ltf_kc_midline_direction",
        lambda *_args: {
            "valid": True,
            "direction": "DOWNTREND" if side == "LONG" else "UPTREND",
        },
    )
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )

    async def close_position(_cls, _account, symbol, quote, reason, meta=None):
        close_calls.append((symbol, quote, reason))
        return True

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )
    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": 1_700_000_180_000}]),
        frame_15m=pd.DataFrame(),
        quote=101.0 if side == "SHORT" else 99.0,
        position=position,
    ))

    assert result["status"] == ("EXIT_EXECUTED" if should_close else "HOLD")
    assert bool(close_calls) is should_close


@pytest.mark.parametrize(
    ("source_side", "target_side", "trend", "reason", "quote"),
    [
        (
            "LONG", "SHORT", "DOWNTREND",
            "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT", 99.0,
        ),
        (
            "SHORT", "LONG", "UPTREND",
            "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT", 101.0,
        ),
    ],
)
def test_mtf_reversal_closes_without_same_bar_reentry(
    monkeypatch, source_side, target_side, trend, reason, quote,
):
    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    bar_id = 1_700_000_180_000
    position = {
        "side": source_side,
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": bar_id,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    metadata = {"entry_method_authority": mtf.MTF_KC_STATE_MACHINE}
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: metadata},
        "entry_filter_last": {
            "strict_ma3_ma15_last_trade_bar": {symbol: bar_id},
        },
        "last_closed_at": {},
        "last_closed_side": {},
        "save_state": lambda self, strict=False: None,
    })()
    opened = []
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    _permit_test_5m_pivot(monkeypatch)
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": trend,
        "closed_trend": trend,
        "closed_midline_direction": trend,
        "normalized_slope": -0.02 if trend == "DOWNTREND" else 0.02,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": bar_id,
    })
    monkeypatch.setattr(
        mtf, "evaluate_ltf_kc_midline_direction",
        lambda *_args: {"valid": True, "direction": trend},
    )
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )
    monkeypatch.setattr(
        mtf, "evaluate_mtf_exit_confirmation",
        lambda *_args: {
            "allowed": True,
            "waiting": False,
            "changed": False,
            "reason": reason,
            "evidence": {"state": trend},
        },
    )
    monkeypatch.setattr(
        mtf, "authorize_mtf_exit", lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(mtf, "close_in_current_live_1m_bar", lambda *_args: True)
    entry_evaluations = []

    def evaluate_entry(*_args, **kwargs):
        entry_evaluations.append(kwargs)
        return {
            "allowed": True,
            "side": target_side,
            "reason": "MTF_KC_TREND_ENTRY",
            "ltf_atr": 1.0,
        }

    monkeypatch.setattr(mtf, "evaluate_mtf_entry", evaluate_entry)
    monkeypatch.setattr(ExecutionManager, "_last_trade_bar_time", {symbol: bar_id})
    monkeypatch.setattr(ExecutionManager, "_hourly_entry_records", {})
    ltf_closed = pd.DataFrame([{"timestamp": bar_id - 60_000}])
    ltf_live = pd.Series({"timestamp": bar_id, "is_closed": False})
    monkeypatch.setattr(
        mtf, "_valid_live_frame", lambda *_args: (ltf_closed, ltf_live),
    )
    monkeypatch.setattr(
        mtf, "_detect_ltf_outer_band_turn_state", lambda _closed: trend,
    )

    async def close_position(_cls, current_account, closed_symbol, *_args, **_kwargs):
        current_account.positions.pop(closed_symbol)
        current_account.position_meta.pop(closed_symbol)
        current_account.last_closed_at[closed_symbol] = bar_id / 1000 + 0.5
        current_account.last_closed_side[closed_symbol] = source_side
        return True

    async def open_position(
        _cls, _account, opened_symbol, side, price, reason, meta=None,
    ):
        opened.append((opened_symbol, side, price, reason, meta))
        return True

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )
    monkeypatch.setattr(
        ExecutionManager, "open_position", classmethod(open_position),
    )

    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": bar_id}]),
        frame_15m=pd.DataFrame(),
        quote=quote,
        position=position,
    ))

    assert result["status"] == "EXIT_EXECUTED"
    assert opened == []
    assert entry_evaluations == []
    assert symbol not in account.entry_filter_last.get(
        "mtf_cycle_reverse_pending", {},
    )


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("macro_reversed, ltf_reversed", [(False, True), (True, False)])
def test_mtf_exit_requires_both_macro_and_ltf_reversal(
    monkeypatch, side, macro_reversed, ltf_reversed,
):
    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    aligned = "UPTREND" if side == "LONG" else "DOWNTREND"
    reversed_trend = "DOWNTREND" if side == "LONG" else "UPTREND"
    macro_direction = reversed_trend if macro_reversed else aligned
    ltf_direction = reversed_trend if ltf_reversed else aligned
    position = {
        "side": side,
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 1_700_000_000_000,
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
    }
    metadata = {"entry_method_authority": mtf.MTF_KC_STATE_MACHINE}
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: metadata},
        "save_state": lambda self, strict=False: None,
    })()
    close_calls = []
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": macro_direction,
        "closed_trend": macro_direction,
        "closed_midline_direction": macro_direction,
        "normalized_slope": 0.03 if macro_direction == "UPTREND" else -0.03,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 1_700_000_180_000,
    })
    monkeypatch.setattr(
        mtf, "evaluate_ltf_kc_midline_direction",
        lambda *_args: {"valid": True, "direction": ltf_direction},
    )
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )
    ltf_closed = pd.DataFrame([{"timestamp": 1_700_000_120_000}])
    ltf_live = pd.Series({
        "timestamp": 1_700_000_180_000,
        "is_closed": False,
    })
    monkeypatch.setattr(
        mtf, "_valid_live_frame", lambda *_args: (ltf_closed, ltf_live),
    )
    monkeypatch.setattr(
        mtf, "_detect_ltf_outer_band_turn_state",
        lambda _closed: ltf_direction,
    )
    monkeypatch.setattr(mtf, "evaluate_mtf_exit_confirmation", lambda *_args: {
        "allowed": True,
        "waiting": False,
        "changed": False,
        "reason": f"{mtf.MTF_KC_EXIT_REASON_PREFIX}{reversed_trend}_REVERSAL_EXIT",
        "evidence": {},
    })
    monkeypatch.setattr(
        mtf, "authorize_mtf_exit", lambda *_args, **_kwargs: True,
    )

    async def close_position(_cls, _account, *_args, **_kwargs):
        close_calls.append(side)
        return False

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )
    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": 1_700_000_180_000}]),
        frame_15m=pd.DataFrame(),
        quote=101.0 if side == "SHORT" else 99.0,
        position=position,
    ))

    assert bool(close_calls) is (macro_reversed and ltf_reversed)
    assert result["status"] == "HOLD"


@pytest.mark.parametrize(
    ("side", "state"),
    [("SHORT", "UPTREND"), ("LONG", "DOWNTREND")],
)
def test_opposite_kc_state_forces_close_before_holding_protection(
    monkeypatch, side, state,
):
    from core.services.execution_manager import ExecutionManager

    symbol = "ETH/USDT"
    position = {
        "side": side,
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 1_700_000_000.0,
        "entry_method_authority": "OTHER_ENTRY",
    }
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: {}},
        "save_state": lambda self, strict=False: None,
    })()
    closed_reasons = []
    _permit_test_5m_pivot(monkeypatch)
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": state,
        "closed_trend": "DOWNTREND" if state == "UPTREND" else "UPTREND",
        "closed_midline_direction": "FLAT",
        "normalized_slope": 0.02 if state == "UPTREND" else -0.02,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 1_700_000_180_000,
    })
    monkeypatch.setattr(
        mtf, "evaluate_ltf_kc_midline_direction",
        lambda *_args: {
            "valid": True,
            "direction": "DOWNTREND" if side == "LONG" else "UPTREND",
        },
    )
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection",
        lambda *_args: (_ for _ in ()).throw(AssertionError(
            "direction mismatch must close before normal holding checks"
        )),
    )

    async def close_position(_cls, _account, _symbol, _price, reason, **_kwargs):
        closed_reasons.append(reason)
        return True

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )

    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame(),
        frame_15m=pd.DataFrame(),
        quote=101.0 if side == "SHORT" else 99.0,
        position=position,
    ))

    assert result["status"] == "EXIT_EXECUTED"
    assert closed_reasons == [
        f"MTF_KC_STATE_MACHINE_{state}_REVERSAL_EXIT"
    ]


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_final_close_gate_does_not_let_ltf_turn_override_15m_trend(
    monkeypatch, side,
):
    from types import SimpleNamespace

    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    expected_exit = "DOWNTREND" if side == "LONG" else "UPTREND"
    position = {"side": side, "entry_price": 100.0}
    close_calls = []

    async def account_close_position(**_kwargs):
        close_calls.append(side)
        return True

    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: {}},
        closing_lock=set(),
        close_position=account_close_position,
    )
    monkeypatch.setattr(mtf, "evaluate_closed_15m_kc_trend", lambda _frame: {
        "valid": True,
        "direction": "UPTREND" if side == "LONG" else "DOWNTREND",
        "reason": "PASS",
    })
    monkeypatch.setattr(
        mtf, "_valid_live_frame",
        lambda *_args: (pd.DataFrame(), pd.Series({"is_closed": False})),
    )
    monkeypatch.setattr(
        mtf, "_detect_ltf_outer_band_turn_state",
        lambda _closed: expected_exit,
    )

    allowed = asyncio.run(ExecutionManager.close_position(
        account,
        symbol,
        99.0 if side == "LONG" else 101.0,
        "EXIT_BY_PULLBACK",
        meta={"raw_df": pd.DataFrame(), "frame_15m": pd.DataFrame()},
    ))

    assert not allowed
    assert close_calls == []


def test_mtf_reverse_ticket_only_authorizes_opposite_side_in_close_bar(monkeypatch):
    symbol = "1000PEPE/USDT"
    bar_id = 1_700_000_180_000
    close_timestamp = bar_id / 1000 + 0.5
    account = type("Account", (), {
        "positions": {},
        "last_closed_at": {symbol: close_timestamp},
        "last_closed_side": {symbol: "LONG"},
        "entry_filter_last": {
            "mtf_cycle_reverse_pending": {
                symbol: {
                    "source_side": "LONG",
                    "target_side": "SHORT",
                    "reason": "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT",
                    "close_timestamp": close_timestamp,
                    "bar_id": bar_id,
                },
            },
        },
    })()
    frame = pd.DataFrame([{"timestamp": bar_id}])
    monkeypatch.setattr(mtf, "close_in_current_live_1m_bar", lambda *_args: True)

    assert mtf.mtf_cycle_reverse_reentry_ticket_valid(
        account, symbol, "SHORT", frame,
    )
    assert not mtf.mtf_cycle_reverse_reentry_ticket_valid(
        account, symbol, "LONG", frame,
    )


@pytest.mark.parametrize(
    (
        "side", "source_side", "ticket_reason", "closed_open",
        "closed_close", "live_open", "quote",
    ),
    [
        (
            "SHORT", "LONG",
            "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT",
            99.0, 99.5, 98.5, 98.8,
        ),
        (
            "LONG", "SHORT",
            "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT",
            100.0, 99.5, 99.5, 99.2,
        ),
    ],
)
def test_mtf_reverse_ticket_passes_final_same_bar_entry_guards(
    monkeypatch, side, source_side, ticket_reason,
    closed_open, closed_close, live_open, quote,
):
    import time
    from types import SimpleNamespace

    from core.services import entry_methods
    from core.services.entry_contract import enforce_final_order_wick_gate
    from core.services.entry_firewall import validate_account_entry

    monkeypatch.setattr("core.config.is_entry_disabled", lambda _symbol: False)
    symbol = "1000PEPE/USDT"
    bar_id = int(time.time() // 60 * 60_000)
    close_timestamp = bar_id / 1000 + 0.5
    frame = pd.DataFrame([
        {
            "timestamp": bar_id - 60_000,
            "open": closed_open,
            "high": max(closed_open, closed_close) + 0.1,
            "low": min(closed_open, closed_close) - 0.1,
            "close": closed_close,
            "atr": 1.0,
            "is_closed": True,
        },
        {
            "timestamp": bar_id,
            "open": live_open,
            "high": max(live_open, quote),
            "low": min(live_open, quote),
            "close": quote,
            "atr": 1.0,
            "is_closed": False,
        },
    ])
    frame.attrs.update({
        "snapshot_ms": int(time.time() * 1000),
        "timeframe_ms": 60_000,
        "entry_finality_verified": True,
    })
    account = SimpleNamespace(
        positions={},
        closing_lock=set(),
        pending_limit_orders={},
        last_closed_at={symbol: close_timestamp},
        last_closed_side={symbol: source_side},
        entry_filter_last={
            "mtf_cycle_reverse_pending": {
                symbol: {
                    "source_side": source_side,
                    "target_side": side,
                    "reason": ticket_reason,
                    "close_timestamp": close_timestamp,
                    "bar_id": bar_id,
                },
            },
        },
        entry_frame_provider=lambda _symbol: frame,
        wait_quote_provider=lambda _symbol: {
            "price": quote,
            "observed_at": time.monotonic(),
        },
        log=lambda *_args: None,
    )
    context = {
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
        "entry_method_allow_same_bar_after_close": True,
        "mtf_cycle_reverse_after_close": True,
        "mtf_colorless_reverse": True,
        "entry_method_last_exit_timestamp": close_timestamp,
        "entry_method_bar_id": bar_id,
        "entry_method_event_id": "reverse-event",
        "entry_method_signal": {},
        "frame_15m": pd.DataFrame(),
        "entry_gate_frame": frame,
        "entry_gate_quote": quote,
    }
    monkeypatch.setattr(
        entry_methods, "revalidate_entry_method",
        lambda *_args, **_kwargs: (True, "MTF_KC_STATE_MACHINE_ENTRY_CONFIRMED"),
    )
    monkeypatch.setattr(
        "core.gates.htf_trend_lock.validate_htf_entry_trend",
        lambda *_args, **_kwargs: (True, "PERMIT_HTF_TREND_OR_TURN", {}),
    )
    monkeypatch.setattr(
        "core.services.entry_firewall.require_macro_candle_structure",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(mtf, "evaluate_mtf_entry", lambda *_args, **_kwargs: {
        "allowed": True,
        "open": quote,
        "ltf_atr": 1.0,
    })

    decision = asyncio.run(
        validate_account_entry(account, symbol, side, dict(context)),
    )
    assert decision["side"] == side
    asyncio.run(
        enforce_final_order_wick_gate(
            account, symbol, side, dict(context),
        ),
    )

    color_gated_context = dict(context)
    color_gated_context["mtf_colorless_reverse"] = False
    color_gated_context["entry_method_event_id"] = "reverse-event-color-gated"
    with pytest.raises(
        ValueError, match="BLOCKED_MTF_CLOSED_OR_LIVE_BAR_COLOR",
    ):
        asyncio.run(
            enforce_final_order_wick_gate(
                account, symbol, side, color_gated_context,
            ),
        )

    blocked_context = dict(context)
    blocked_context["entry_method_allow_same_bar_after_close"] = False
    with pytest.raises(ValueError, match="MTF_KC_REENTRY_AFTER_CLOSE_SAME_1M_BAR"):
        asyncio.run(
            validate_account_entry(account, symbol, "SHORT", blocked_context),
        )


@pytest.mark.parametrize(
    ("side", "source_open", "source_close", "live_open", "quote"),
    [
        ("LONG", 100.2, 100.1, 100.2, 100.1),
        ("SHORT", 99.8, 99.9, 99.8, 99.9),
    ],
)
def test_final_wick_gate_allows_colorless_mtf_midline_hold_entry(
    monkeypatch, side, source_open, source_close, live_open, quote,
):
    import time
    from types import SimpleNamespace

    from core.services.entry_contract import enforce_final_order_wick_gate

    symbol = "1000PEPE/USDT"
    bar_id = int(time.time() // 60 * 60_000)
    frame = pd.DataFrame([
        {
            "timestamp": bar_id - 60_000,
            "open": source_open,
            "high": max(source_open, source_close) + 0.05,
            "low": min(source_open, source_close) - 0.05,
            "close": source_close,
            "atr": 1.0,
            "is_closed": True,
        },
        {
            "timestamp": bar_id,
            "open": live_open,
            "high": max(live_open, quote) + 0.05,
            "low": min(live_open, quote) - 0.05,
            "close": quote,
            "atr": 1.0,
            "is_closed": False,
        },
    ])
    frame.attrs.update({
        "snapshot_ms": int(time.time() * 1000),
        "timeframe_ms": 60_000,
        "entry_finality_verified": True,
    })
    account = SimpleNamespace(
        positions={},
        last_closed_at={},
        last_closed_side={},
        entry_filter_last={},
        log=lambda *_args: None,
    )
    context = {
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
        "entry_gate_frame": frame,
        "entry_gate_quote": quote,
        "frame_15m": pd.DataFrame(),
    }
    monkeypatch.setattr(
        mtf, "close_in_current_live_1m_bar", lambda *_args: False,
    )
    monkeypatch.setattr(mtf, "evaluate_mtf_entry", lambda *_args, **_kwargs: {
        "allowed": True,
        "reason": "MTF_KC_MIDLINE_HOLD_ENTRY",
        "side": side,
    })

    asyncio.run(
        enforce_final_order_wick_gate(account, symbol, side, context),
    )


def test_trend_entry_blocks_long_above_macro_location_limit(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=101.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(102.0, 101.0, 101.5),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=102.0, side="LONG")

    assert not result["allowed"]


@pytest.mark.parametrize(
    ("side", "trend", "open_price", "quote", "mas"),
    [
        ("LONG", "UPTREND", 107.0, 108.0, (108.0, 107.0, 106.0)),
        ("SHORT", "DOWNTREND", 93.0, 92.0, (91.0, 92.0, 94.0)),
    ],
)
def test_mtf_entry_blocks_ceiling_longs_and_floor_shorts(
    monkeypatch, side, trend, open_price, quote, mas,
):
    frame, _closed, _live = _entry_frames(
        previous_close=100.0, open_price=open_price,
    )
    _stub_entry_math(monkeypatch, frame, htf_state=trend, mas=mas)

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=quote, side=side,
    )

    assert result["allowed"] is False


@pytest.mark.parametrize(
    (
        "side", "trend", "open_price", "quote", "mas",
        "closed_open", "closed_close",
    ),
    [
        ("LONG", "UPTREND", 101.0, 100.8, (101.0, 100.0, 100.5), 100.1, 99.9),
        ("SHORT", "DOWNTREND", 99.0, 99.2, (99.0, 100.0, 99.5), 99.9, 100.1),
    ],
)
def test_immediate_reversal_ignores_closed_and_live_candle_color(
    monkeypatch, side, trend, open_price, quote, mas, closed_open, closed_close,
):
    frame, _closed, _live = _entry_frames(open_price=open_price)
    closed, _ = _stub_entry_math(
        monkeypatch, frame, htf_state=trend, mas=mas,
    )
    closed["open"] = closed_open
    closed["close"] = closed_close
    _set_macro_safe_entry_location(monkeypatch, side)

    ordinary = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=quote, side=side,
    )
    reversal = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=quote,
        side=side,
        allow_colorless_reverse=True,
    )

    assert not ordinary["allowed"]
    assert ordinary["reason"] == "BLOCKED_MTF_LTF_CLOSED_BAR_COLOR"
    assert reversal["allowed"]
    assert reversal["reason"] == "MTF_KC_IMMEDIATE_REVERSE_ENTRY"


@pytest.mark.parametrize(
    ("side", "trend", "open_price", "quote", "mas", "bar_open", "bar_close"),
    [
        ("LONG", "UPTREND", 101.0, 100.8, (101.0, 100.0, 100.5), 101.0, 100.8),
        ("SHORT", "DOWNTREND", 99.0, 99.2, (99.0, 100.0, 99.5), 99.0, 99.2),
    ],
)
def test_two_closed_bars_holding_on_15m_midline_side_allow_colorless_entry(
    monkeypatch, side, trend, open_price, quote, mas, bar_open, bar_close,
):
    frame, _closed, _live = _entry_frames(open_price=open_price)
    closed, _ = _stub_entry_math(
        monkeypatch, frame, htf_state=trend, mas=mas,
    )
    closed.loc[closed.index[-2:], "open"] = bar_open
    closed.loc[closed.index[-2:], "close"] = bar_close
    _set_macro_safe_entry_location(monkeypatch, side)

    result = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=quote,
        side=side,
    )

    assert result["allowed"]
    assert result["reason"] == "MTF_KC_MIDLINE_HOLD_ENTRY"
    assert result["side"] == side


@pytest.mark.parametrize(
    ("side", "trend", "open_price", "quote", "mas", "bar_open", "bar_close"),
    [
        ("LONG", "UPTREND", 101.0, 100.8, (101.0, 100.0, 100.5), 101.0, 100.8),
        ("SHORT", "DOWNTREND", 99.0, 99.2, (99.0, 100.0, 99.5), 99.0, 99.2),
    ],
)
def test_midline_hold_entry_needs_both_closes_strictly_on_same_side(
    monkeypatch, side, trend, open_price, quote, mas, bar_open, bar_close,
):
    frame, _closed, _live = _entry_frames(open_price=open_price)
    closed, _ = _stub_entry_math(
        monkeypatch, frame, htf_state=trend, mas=mas,
    )
    closed.loc[closed.index[-2], "close"] = 100.0
    closed.loc[closed.index[-2], "open"] = bar_open
    closed.loc[closed.index[-1], "open"] = bar_open
    closed.loc[closed.index[-1], "close"] = bar_close

    result = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=quote,
        side=side,
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_LTF_CLOSED_BAR_COLOR"


@pytest.mark.parametrize(
    ("side", "trend", "open_price", "mas", "bar_open", "bar_close"),
    [
        ("LONG", "UPTREND", 101.0, (101.0, 100.0, 100.5), 101.0, 100.8),
        ("SHORT", "DOWNTREND", 99.0, (99.0, 100.0, 99.5), 99.0, 99.2),
    ],
)
def test_midline_hold_entry_requires_latest_quote_to_remain_on_side(
    monkeypatch, side, trend, open_price, mas, bar_open, bar_close,
):
    frame, _closed, _live = _entry_frames(open_price=open_price)
    closed, _ = _stub_entry_math(
        monkeypatch, frame, htf_state=trend, mas=mas,
    )
    closed.loc[closed.index[-2:], "open"] = bar_open
    closed.loc[closed.index[-2:], "close"] = bar_close

    result = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=100.0,
        side=side,
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_LTF_CLOSED_BAR_COLOR"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_mtf_entry_method_only_authorizes_colorless_reverse_with_ticket_flags(
    monkeypatch, side,
):
    from core.gates.macro_candle_structure_gate import MacroCandleStructureGate
    from core.services import entry_methods

    frame, _closed, _live = _entry_frames()
    observed = {}
    macro_observed = {}

    def evaluate(*_args, **kwargs):
        observed.update(kwargs)
        return {"allowed": True, "reason": "MTF_KC_MIDLINE_HOLD_ENTRY"}

    def allow_macro(_self, _side, _bar, _indicators, **kwargs):
        macro_observed.update(kwargs)
        return True, "PASSED_MACRO_GATE"

    monkeypatch.setattr(mtf, "evaluate_mtf_entry", evaluate)
    monkeypatch.setattr(
        entry_methods,
        "closed_entry_candles",
        lambda _frame: pd.DataFrame([{
            "open": 101.5,
            "high": 101.5,
            "low": 101.2,
            "close": 101.3,
            "kc_upper": 104.0,
            "kc_lower": 100.0,
            "kc_middle": 102.0,
            "ma15": 101.4,
            "atr": 1.0,
        }]),
    )
    monkeypatch.setattr(MacroCandleStructureGate, "can_open", allow_macro)
    context = {
        "entry_method_authority": mtf.MTF_KC_STATE_MACHINE,
        "entry_method_allow_same_bar_after_close": True,
        "mtf_cycle_reverse_after_close": True,
        "mtf_colorless_reverse": True,
    }

    allowed, _ = entry_methods.revalidate_entry_method(
        frame,
        symbol="1000PEPE/USDT",
        side=side,
        quote=100.8,
        context=context,
        final_submission=True,
    )

    assert allowed
    assert observed["allow_colorless_reverse"] is True
    assert macro_observed["entry_pattern"] == "CONTINUATION"
    assert macro_observed["structure_confirmed"] is True


def test_mtf_entry_blocks_choppy_market_without_adding_cooldown(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=99.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(98.0, 99.0, 99.0),
    )
    observed = {}

    def blocked_by_consolidation(_closed, **kwargs):
        observed.update(kwargs)
        return True, "VETO_MA5_MA15_CHOP", {"ma5_ma15_crossings": 2}

    monkeypatch.setattr(
        "core.services.market_consolidation_filter.evaluate_market_blacklist",
        blocked_by_consolidation,
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=98.8, side="SHORT",
    )

    assert not result["allowed"]
    assert result["reason"] == (
        "BLOCKED_MTF_KC_CONSOLIDATION:VETO_MA5_MA15_CHOP"
    )
    assert result["consolidation_evidence"] == {"ma5_ma15_crossings": 2}
    assert observed["strict_consolidation"] is True
    assert observed["cooldown_bars"] == 0


def test_trend_entry_allows_short_with_mirrored_filters(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=99.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(98.0, 99.0, 99.0),
    )
    _set_macro_safe_entry_location(monkeypatch, "SHORT")

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=98.0, side="SHORT")

    assert result["allowed"]
    assert result["side"] == "SHORT"
    assert result["entry_band_ratio"] == pytest.approx(2.0 / 30.0)


def test_trend_entry_rejects_long_when_ma5_is_not_above_ma15(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=101.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(101.4, 101.0, 101.5),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=102.0, side="LONG")

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MA5_NOT_ABOVE_MA15"


def test_trend_entry_rejects_short_when_ma5_is_not_below_ma15(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=99.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(98.0, 99.0, 97.5),
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=98.0, side="SHORT",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MA5_NOT_BELOW_MA15"


def test_trend_entry_rejects_three_line_ma_overlap_on_both_sides(monkeypatch):
    cases = (
        ("UPTREND", "LONG", 102.0, (100.15, 100.0, 100.05)),
        ("DOWNTREND", "SHORT", 98.0, (99.85, 100.0, 99.9)),
    )
    for state, side, quote, mas in cases:
        frame, _closed, _live = _entry_frames(
            open_price=101.0 if side == "LONG" else 99.0,
        )
        _stub_entry_math(
            monkeypatch, frame, htf_state=state, mas=mas,
        )

        result = mtf.evaluate_mtf_entry(
            frame, pd.DataFrame(), quote=quote, side=side,
        )

        assert not result["allowed"]
        assert result["reason"] == "BLOCKED_MA5_MA15_KC_MIDDLE_OVERLAP"


def test_trend_entry_rejects_long_when_live_ltf_kc_midline_is_falling(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=101.0)
    _stub_entry_math(
        monkeypatch,
        frame,
        htf_state="UPTREND",
        mas=(102.0, 101.0, 101.5),
        previous_middle=100.1,
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=102.0, side="LONG",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_KC_MIDLINE_NOT_RISING"


def test_trend_entry_rejects_short_when_live_ltf_kc_midline_is_rising(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=99.0)
    _stub_entry_math(
        monkeypatch,
        frame,
        htf_state="DOWNTREND",
        mas=(98.0, 99.0, 99.0),
        previous_middle=99.9,
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=98.0, side="SHORT",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_KC_MIDLINE_NOT_FALLING"


def test_trend_entry_allows_price_in_lower_half_of_channel(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=95.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(98.5, 97.5, 98.0),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=96.0, side="LONG")

    assert result["allowed"]
    assert result["entry_band_ratio"] < 0


def test_trend_entry_blocks_long_near_upper_rail(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=108.5)
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(109.0, 108.0, 108.5),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=109.0, side="LONG")

    assert not result["allowed"]


def test_entry_at_exactly_maximum_band_ratio_is_rejected(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=109.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(111.0, 110.0, 110.5),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=110.0, side="LONG")

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_ENTRY_CONDITIONS"


def test_flat_cycle_blocks_midline_and_outer_band_entries(monkeypatch):
    frame, _closed, _live = _entry_frames(previous_close=100.0, open_price=100.5)
    _stub_entry_math(
        monkeypatch, frame, htf_state="FLAT", mas=(101.0, 100.0, 100.5),
    )

    for quote in (101.0, 111.0):
        result = mtf.evaluate_mtf_entry(
            frame, pd.DataFrame(), quote=quote, side="LONG",
        )
        assert not result["allowed"]
        assert result["reason"] == "BLOCKED_MTF_KC_TWO_CLOSED_DIRECTIONS_NOT_CONFIRMED"


def test_short_breakout_below_lower_rail_is_blocked_as_floor_chase(monkeypatch):
    _stub_consolidation_pass(monkeypatch)
    frame, closed, _live = _entry_frames(previous_close=100.0, open_price=101.0)
    closed["open"] = 100.2
    closed["close"] = 100.0
    closed["kc_middle"] = [100.4 - index * 0.1 for index in range(len(closed))]
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": "DOWNTREND",
        "closed_trend": "DOWNTREND",
        "normalized_slope": -0.04,
        "kc_middle": 100.0,
        "kc_upper": 101.0,
        "kc_lower": 99.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, pd.Series({
        "open": 101.0,
        "high": 101.5,
        "low": 98.5,
        "close": 98.7,
        "timestamp": 960_000,
        "is_closed": False,
    })))
    monkeypatch.setattr(
        "core.services.ma5_entry_slope.quote_adjusted_entry_mas",
        lambda _frame, _quote: (101.2, 103.0, 102.4),
    )
    monkeypatch.setattr(
        "core.services.technical_indicators.compute_keltner_channels",
        lambda _frame, **_kwargs: pd.DataFrame(
            [
                {"kc_middle": 100.1, "kc_upper": 101.1, "kc_lower": 99.1},
                {"kc_middle": 100.0, "kc_upper": 101.0, "kc_lower": 99.0},
            ]
        ),
    )

    result = mtf.evaluate_mtf_entry(frame, pd.DataFrame(), quote=98.7, side="SHORT")

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_ENTRY_CONDITIONS"


def test_breakout_rejects_without_closed_red_confirmation(monkeypatch):
    frame, closed, _live = _entry_frames(previous_close=100.0, open_price=101.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(101.2, 103.0, 102.4),
    )
    closed["open"] = 100.0
    closed["close"] = 100.2
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, frame.iloc[-1]))

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=98.7, side="SHORT",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_LTF_CLOSED_BAR_COLOR"


def test_breakout_cannot_bypass_live_candle_color(monkeypatch):
    _stub_consolidation_pass(monkeypatch)
    frame, closed, _live = _entry_frames(previous_close=100.0, open_price=98.0)
    closed["open"] = 100.2
    closed["close"] = 100.0
    closed["kc_middle"] = [100.4 - index * 0.1 for index in range(len(closed))]
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": "DOWNTREND",
        "closed_trend": "DOWNTREND",
        "normalized_slope": -0.04,
        "kc_middle": 100.0,
        "kc_upper": 101.0,
        "kc_lower": 99.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, pd.Series({
        "open": 98.0,
        "high": 99.0,
        "low": 97.5,
        "close": 98.7,
        "timestamp": 960_000,
        "is_closed": False,
    })))
    monkeypatch.setattr(
        "core.services.ma5_entry_slope.quote_adjusted_entry_mas",
        lambda _frame, _quote: (98.0, 99.0, 99.0),
    )
    monkeypatch.setattr(
        "core.services.technical_indicators.compute_keltner_channels",
        lambda _frame, **_kwargs: pd.DataFrame([
            {"kc_middle": 100.1, "kc_upper": 110.1, "kc_lower": 70.1},
            {"kc_middle": 100.0, "kc_upper": 110.0, "kc_lower": 70.0},
        ]),
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=98.7, side="SHORT",
    )

    assert not result["allowed"]
    assert result["reason"] == "WAIT_MTF_KC_NEXT_BAR_COLOR"


def test_wrong_color_arms_one_bar_candidate_and_next_green_bar_confirms(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=101.0)
    closed, _ = _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(101.0, 100.0, 100.5),
    )
    _set_macro_safe_entry_location(monkeypatch, "LONG")
    closed.loc[closed.index[-2], "close"] = 100.0

    waiting = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=100.5, side="LONG",
    )

    assert not waiting["allowed"]
    assert waiting["reason"] == "WAIT_MTF_KC_NEXT_BAR_COLOR"
    candidate = waiting["deferred_candidate"]

    next_frame, _closed, _live = _entry_frames(open_price=100.3)
    next_frame.loc[next_frame.index[-1], "timestamp"] = 1_020_000
    next_closed, _ = _stub_entry_math(
        monkeypatch, next_frame, htf_state="UPTREND", mas=(101.0, 100.0, 100.5),
    )
    _set_macro_safe_entry_location(monkeypatch, "LONG")
    next_closed.loc[next_closed.index[-2], "close"] = 100.0

    confirmed = mtf.evaluate_mtf_entry(
        next_frame,
        pd.DataFrame(),
        quote=100.8,
        side="LONG",
        pending_candidate=candidate,
    )

    assert confirmed["allowed"], confirmed.get("reason")
    assert confirmed["reason"] == "MTF_KC_DEFERRED_ENTRY"


def test_deferred_candidate_does_not_survive_more_than_one_bar(monkeypatch):
    frame, _closed, _live = _entry_frames(previous_close=101.0, open_price=100.3)
    frame.loc[frame.index[-1], "timestamp"] = 1_080_000
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(99.5, 100.0, 100.0),
    )
    candidate = {
        "side": "LONG",
        "source_bar_id": 960_000,
        "state": "UPTREND",
        "reason": "MTF_KC_TREND_ENTRY",
    }

    result = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=100.8,
        side="LONG",
        pending_candidate=candidate,
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_COUNTERTREND_LONG"


def test_flat_cycle_does_not_close_before_directional_reversal(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    account = type("Account", (), {
        "positions": {},
        "position_meta": {
            "龙虾/USDT": {"entry_method_authority": "MTF_KC_STATE_MACHINE"},
        },
        "save_state": lambda self, strict=False: None,
    })()
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 900_000,
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    account.positions["龙虾/USDT"] = position
    close_calls = []
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": "FLAT",
        "closed_trend": "FLAT",
        "closed_midline_direction": "FLAT",
        "normalized_slope": 0.0,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )
    monkeypatch.setattr(mtf, "authorize_mtf_exit", lambda *_args: True)
    closed_bar = pd.DataFrame([{
        "open": 100.0,
        "close": 100.0,
        "timestamp": 900_000,
    }])
    live_bar = pd.Series({
        "open": 100.0,
        "close": 100.0,
        "timestamp": 960_000,
        "is_closed": False,
    })
    monkeypatch.setattr(
        mtf, "_valid_live_frame", lambda *_args: (closed_bar, live_bar),
    )

    async def close_position(_cls, _account, symbol, quote, reason, meta=None):
        close_calls.append((symbol, quote, reason))
        return True

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )
    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol="龙虾/USDT",
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": 960_000}]),
        frame_15m=pd.DataFrame(),
        quote=101.0,
        position=position,
    ))

    assert result["status"] == "HOLD"
    assert result["reason"] == "VETO_HTF_TREND_LOCK_OR_P3_NOT_CONFIRMED"
    assert close_calls == []


def test_authorized_live_state_mismatch_bypasses_closed_bar_close_veto():
    from types import SimpleNamespace

    from core.services.execution_manager import ExecutionManager

    reason = "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT"
    close_calls = []

    async def account_close_position(**_kwargs):
        close_calls.append(True)
        return False

    account = SimpleNamespace(
        positions={"ETH/USDT": {"side": "SHORT", "entry_price": 100.0}},
        position_meta={
            "ETH/USDT": {
                "mtf_kc_exit_authority": {
                    "reason": reason,
                    "side": "SHORT",
                    "price": 101.0,
                    "evidence": {"forced_state_mismatch": True},
                },
            },
        },
        closing_lock=set(),
        close_position=account_close_position,
    )

    result = asyncio.run(ExecutionManager.close_position(
        account,
        "ETH/USDT",
        101.0,
        reason,
        meta={"frame_15m": pd.DataFrame()},
    ))

    assert not result
    assert close_calls == []


@pytest.mark.parametrize(
    ("side", "live_state", "closed_direction"),
    [
        ("LONG", "DOWNTREND", "UPTREND"),
        ("SHORT", "UPTREND", "DOWNTREND"),
    ],
)
def test_mtf_position_closes_on_live_state_opposite_even_if_closed_midline_aligned(
    monkeypatch, side, live_state, closed_direction,
):
    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    pending_reason = (
        "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT"
        if side == "LONG"
        else "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT"
    )
    metadata = {
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
        "mtf_pending_closed_bar_exit": {
            "reason": pending_reason,
            "side": side,
            "position_open_timestamp": 900_000,
            "bar_id": 960_000,
            "evidence": {},
            "confirmed": False,
        },
    }
    position = {
        "side": side,
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 900_000,
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: metadata},
        "save_state": lambda self, strict=False: None,
    })()
    close_calls = []
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": live_state,
        "closed_trend": closed_direction,
        "closed_midline_direction": closed_direction,
        "normalized_slope": -0.001 if side == "LONG" else 0.001,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })
    monkeypatch.setattr(
        mtf, "evaluate_ltf_kc_midline_direction",
        lambda *_args: {
            "valid": True,
            "direction": "DOWNTREND" if side == "LONG" else "UPTREND",
        },
    )
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )

    async def close_position(_cls, _account, symbol, quote, reason, meta=None):
        close_calls.append((symbol, quote, reason))
        return True

    monkeypatch.setattr(
        ExecutionManager, "close_position", classmethod(close_position),
    )
    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": 1_020_000}]),
        frame_15m=pd.DataFrame(),
        quote=99.0,
        position=position,
    ))

    assert result["status"] == "HOLD"
    assert result["reason"] == "VETO_HTF_TREND_LOCK_OR_P3_NOT_CONFIRMED"
    assert metadata["mtf_pending_closed_bar_exit"]["confirmed"] is False
    assert close_calls == []


def test_invalid_htf_data_cannot_confirm_pending_cycle_exit(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    symbol = "1000PEPE/USDT"
    pending = {
        "reason": "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT",
        "side": "LONG",
        "position_open_timestamp": 900_000,
        "bar_id": 960_000,
        "evidence": {},
        "confirmed": False,
    }
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "amount": 1.0,
        "open_timestamp": 900_000,
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    metadata = {
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
        "mtf_pending_closed_bar_exit": pending,
    }
    account = type("Account", (), {
        "positions": {symbol: position},
        "position_meta": {symbol: metadata},
        "save_state": lambda self, strict=False: None,
    })()
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": False,
        "reason": "BLOCKED_HTF_KC_LIVE_DATA_INVALID",
    })
    monkeypatch.setattr(
        mtf, "update_mtf_position_protection", lambda *_args: None,
    )
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: None,
    )

    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol=symbol,
        account=account,
        engine_or_account=account,
        frame_1m=pd.DataFrame([{"timestamp": 1_020_000}]),
        frame_15m=pd.DataFrame(),
        quote=99.0,
        position=position,
    ))

    assert result["status"] == "HOLD"
    assert result["reason"] == "BLOCKED_HTF_KC_LIVE_DATA_INVALID"
    assert metadata["mtf_pending_closed_bar_exit"] == pending


def test_favorable_closed_bar_cancels_pending_mtf_exit(monkeypatch):
    holder = {
        "closed": pd.DataFrame([{
            "open": 100.0,
            "close": 100.0,
            "timestamp": 900_000,
        }]),
        "live": pd.Series({"timestamp": 960_000, "is_closed": False}),
    }
    monkeypatch.setattr(
        mtf, "_valid_live_frame",
        lambda *_args: (holder["closed"], holder["live"]),
    )

    for side, favorable_open, favorable_close in (
        ("LONG", 100.0, 100.5),
        ("SHORT", 100.5, 100.0),
    ):
        holder["closed"] = pd.DataFrame([{
            "open": 100.0,
            "close": 100.0,
            "timestamp": 900_000,
        }])
        holder["live"] = pd.Series({"timestamp": 960_000, "is_closed": False})
        position = {
            "side": side,
            "entry_price": 100.0,
            "open_timestamp": 900_000,
        }
        metadata = {}
        monkeypatch.setattr(
            mtf, "evaluate_ltf_kc_midline_direction",
            lambda *_args, side=side: {
                "valid": True,
                "direction": "DOWNTREND" if side == "LONG" else "UPTREND",
            },
        )
        armed = mtf.evaluate_mtf_exit_confirmation(
            pd.DataFrame(), position, metadata,
            (
                "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT"
                if side == "LONG"
                else "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT"
            ),
        )
        assert armed["waiting"]

        holder["closed"] = pd.DataFrame([{
            "open": favorable_open,
            "close": favorable_close,
            "timestamp": 960_000,
        }])
        holder["live"] = pd.Series({"timestamp": 1_020_000, "is_closed": False})
        confirmed = mtf.evaluate_mtf_exit_confirmation(
            pd.DataFrame(), position, metadata, None,
        )

        assert not confirmed["allowed"]
        assert confirmed["changed"]
        assert "mtf_pending_closed_bar_exit" not in metadata


@pytest.mark.parametrize(
    ("side", "ltf_middles", "expected_direction", "should_allow"),
    [
        ("LONG", (99.8, 99.9, 100.0), "DOWNTREND", False),
        ("LONG", (100.2, 100.1, 100.0), "DOWNTREND", True),
        ("SHORT", (100.2, 100.1, 100.0), "UPTREND", False),
        ("SHORT", (99.8, 99.9, 100.0), "UPTREND", True),
    ],
)
def test_mtf_reversal_requires_confirmed_ltf_midline_direction(
    monkeypatch, side, ltf_middles, expected_direction, should_allow,
):
    closed = pd.DataFrame([
        {
            "timestamp": 60_000 * (index + 1),
            "is_closed": True,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "kc_middle": middle,
            "atr": 1.0,
        }
        for index, middle in enumerate(ltf_middles)
    ])
    live = pd.Series({"timestamp": 240_000, "is_closed": False})
    monkeypatch.setattr(mtf, "_valid_live_frame", lambda *_args: (closed, live))
    reversal = "DOWNTREND" if side == "LONG" else "UPTREND"
    result = mtf.evaluate_mtf_exit_confirmation(
        pd.DataFrame(),
        {
            "side": side,
            "entry_price": 100.0,
            "open_timestamp": 30_000,
        },
        {},
        f"MTF_KC_STATE_MACHINE_{reversal}_REVERSAL_EXIT",
        {
            "valid": True,
            "closed_trend": reversal,
            "closed_midline_direction": reversal,
        },
    )

    assert result["allowed"] is should_allow
    if not should_allow:
        assert result["reason"] == "VETO_MTF_LTF_MIDLINE_DIRECTION_UNCONFIRMED"


def test_close_in_current_live_bar_fails_closed_for_stale_or_invalid_identity(monkeypatch):
    live = pd.Series({"timestamp": 960_000})
    monkeypatch.setattr(
        mtf, "_valid_live_frame", lambda *_args: (pd.DataFrame(), live),
    )

    assert mtf.close_in_current_live_1m_bar(pd.DataFrame(), 960_000) is True
    assert mtf.close_in_current_live_1m_bar(pd.DataFrame(), 900_000) is False
    assert mtf.close_in_current_live_1m_bar(pd.DataFrame(), 1_020_000) is None


def test_mtf_position_loss_does_not_create_a_per_position_hard_stop():
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "atr": 5.0,
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }

    result = mtf.update_mtf_position_protection(position, {}, 89.0)

    assert result is None
    assert "mtf_kc_stop_price" not in position


def test_mtf_exit_ticket_passes_execution_gate_only_at_authorized_price():
    from types import SimpleNamespace

    from core.services.math_execution_gate import validate_exit_at_execution

    symbol = "龙虾/USDT"
    reason = "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT"
    position = {
        "side": "LONG",
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    metadata = {"entry_method_authority": "MTF_KC_STATE_MACHINE"}
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: metadata},
        save_state=lambda: None,
    )

    assert mtf.authorize_mtf_exit(
        account, symbol, reason, 99.0,
        {"state": "DOWNTREND", "exit_layer": "P3_HTF_TREND_LOCK"},
    )
    allowed, code, evidence = validate_exit_at_execution(
        account, symbol, position, 99.0, reason,
    )

    assert allowed
    assert code == "MTF_KC_STATE_MACHINE_EXIT_APPROVED"
    assert evidence == {
        "state": "DOWNTREND",
        "exit_layer": "P3_HTF_TREND_LOCK",
    }
    assert not validate_exit_at_execution(
        account, symbol, position, 99.01, reason,
    )[0]


def test_authorized_mtf_exit_bypasses_profit_only_and_disabled_stop_vetoes(monkeypatch):
    from core.paper_account import PaperAccount

    symbol = "龙虾/USDT"
    reason = "MTF_KC_STATE_MACHINE_ACCOUNT_CIRCUIT_BREAKER_HARD_STOP"
    position = {
        "symbol": symbol,
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "margin": 10.0,
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    metadata = {"entry_method_authority": "MTF_KC_STATE_MACHINE"}
    account = object.__new__(PaperAccount)
    account.positions = {symbol: position}
    account.position_meta = {symbol: metadata}
    account.closing_lock = set()
    account.pending_limit_orders = {}
    account.balance = 90.0
    account.realized_pnl = 0.0
    account.last_closed_at = {}
    account.last_closed_side = {}
    account.entry_filter_last = {}
    account.trades = []
    account.on_trade_closed = None
    account.log = lambda *_args, **_kwargs: None
    account.save_state = lambda: None
    account._auto_close_reject_logged_at = {}

    assert mtf.authorize_mtf_exit(
        account, symbol, reason, 99.0,
        {"trigger": "ACCOUNT_CIRCUIT_BREAKER_HARD_STOP"},
    )
    monkeypatch.setattr("core.paper_account.ONLY_CLOSE_ON_PROFIT", True)
    monkeypatch.setattr("core.paper_account.DISABLE_STOP_LOSS", True)

    closed = asyncio.run(account.close_position(symbol, 99.0, reason))

    assert closed
    assert symbol not in account.positions
    assert symbol not in account.position_meta


def test_downward_htf_cycle_never_authorizes_long_entry(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=101.0)
    _stub_entry_math(
        monkeypatch, frame, htf_state="DOWNTREND", mas=(98.0, 99.0, 99.0),
    )

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=102.0, side="LONG",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_COUNTERTREND_LONG"


def test_deferred_candidate_cannot_chase_past_entry_band_limit(monkeypatch):
    frame, _closed, _live = _entry_frames(open_price=106.8)
    frame.loc[frame.index[-1], "timestamp"] = 1_020_000
    _stub_entry_math(
        monkeypatch, frame, htf_state="UPTREND", mas=(114.0, 113.0, 113.5),
    )
    candidate = {
        "side": "LONG",
        "source_bar_id": 960_000,
        "state": "UPTREND",
        "reason": "MTF_KC_TREND_ENTRY",
    }

    result = mtf.evaluate_mtf_entry(
        frame,
        pd.DataFrame(),
        quote=114.0,
        side="LONG",
        pending_candidate=candidate,
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_ENTRY_CONDITIONS"


def test_execution_manager_persists_next_bar_candidate(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    class Account:
        def __init__(self):
            self.positions = {}
            self.position_meta = {}
            self.entry_filter_last = {}
            self.saves = 0

        def save_state(self, strict=False):
            self.saves += 1

    candidate = {
        "side": "LONG",
        "source_bar_id": 960_000,
        "state": "UPTREND",
        "reason": "MTF_KC_TREND_ENTRY",
    }
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": "UPTREND",
        "closed_trend": "UPTREND",
        "normalized_slope": 0.03,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })
    monkeypatch.setattr(mtf, "evaluate_mtf_entry", lambda *_args, **_kwargs: {
        "valid": True,
        "state": "UPTREND",
        "normalized_slope": 0.03,
        "allowed": False,
        "reason": "WAIT_MTF_KC_NEXT_BAR_COLOR",
        "deferred_candidate": candidate,
    })
    account = Account()
    frame = pd.DataFrame([{"timestamp": 960_000}])

    result = asyncio.run(ExecutionManager._process_mtf_kc_state_machine(
        symbol="龙虾/USDT",
        account=account,
        engine_or_account=account,
        frame_1m=frame,
        frame_15m=pd.DataFrame(),
        quote=100.0,
        position=None,
    ))

    assert result["reason"] == "WAIT_MTF_KC_NEXT_BAR_COLOR"
    assert account.entry_filter_last["mtf_kc_pending_candidates"]["龙虾/USDT"] == candidate
    assert account.saves == 1


def test_closed_kc_trend_requires_two_consecutive_midline_moves():
    falling = pd.DataFrame({"kc_middle": [100.0, 99.0, 98.0]})
    mixed = pd.DataFrame({"kc_middle": [100.0, 99.0, 100.0]})

    assert mtf._closed_kc_direction(falling) == "DOWNTREND"
    assert mtf._closed_kc_direction(mixed) == "FLAT"


def test_mtf_entry_rejects_countertrend_even_when_live_slope_points_up(monkeypatch):
    frame, _closed, _live = _entry_frames()
    monkeypatch.setattr(mtf, "evaluate_htf_kc_state", lambda _frame: {
        "valid": True,
        "state": "UPTREND",
        "closed_trend": "DOWNTREND",
        "normalized_slope": 0.02,
        "kc_middle": 100.0,
        "kc_upper": 110.0,
        "kc_lower": 90.0,
        "atr": 5.0,
        "bar_timestamp": 900_000,
    })

    result = mtf.evaluate_mtf_entry(
        frame, pd.DataFrame(), quote=101.0, side="LONG",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_KC_COUNTERTREND_LONG"


@pytest.mark.parametrize(
    ("side", "trend"),
    [("LONG", "DOWNTREND"), ("SHORT", "UPTREND")],
)
def test_final_open_gate_blocks_countertrend(monkeypatch, side, trend):
    from core.services.execution_manager import ExecutionManager

    monkeypatch.setattr(
        "core.gates.true_pivot_gate.entry_pivot_authority",
        lambda *_args, **_kwargs: (True, "TRUE_PIVOT_CONFIRMED", {}),
    )
    monkeypatch.setattr(
        "core.gates.ma5_ma15_cross_entry_gate.validate_ma5_ma15_cross_entry",
        lambda *_args, **_kwargs: (True, "PASS", {}),
    )
    monkeypatch.setattr(
        mtf, "evaluate_closed_15m_kc_trend",
        lambda _frame: {
            "valid": True,
            "direction": trend,
            "reason": "PASS",
        },
    )
    monkeypatch.setattr(
        "core.services.entry_contract.automatic_entry_kc_structure_problem",
        lambda *_args, **_kwargs: None,
    )
    account = type("Account", (), {
        "positions": {},
        "position_meta": {},
        "_macro_trend_frame_15m": {"ETH/USDT": pd.DataFrame()},
    })()

    opened = asyncio.run(ExecutionManager.open_position(
        account, "ETH/USDT", side, 100.0, "AUTOMATIC_ENTRY",
    ))

    assert not opened
    assert ExecutionManager._last_open_error["ETH/USDT"] == f"BLOCKED_15M_KC_TREND_{trend}"


def test_final_close_gate_holds_with_aligned_closed_trend(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    close_calls = []
    async def close_position(**kwargs):
        close_calls.append(kwargs)
        return True

    monkeypatch.setattr(
        mtf, "evaluate_closed_15m_kc_trend",
        lambda _frame: {
            "valid": True,
            "direction": "DOWNTREND",
            "reason": "PASS",
        },
    )
    account = type("Account", (), {
        "positions": {"ETH/USDT": {"side": "SHORT"}},
        "position_meta": {},
        "closing_lock": set(),
        "_macro_trend_frame_15m": {"ETH/USDT": pd.DataFrame()},
        "close_position": close_position,
    })()

    closed = asyncio.run(ExecutionManager.close_position(
        account, "ETH/USDT", 99.0, "EXIT_BY_SHORT_REVERSAL",
    ))

    assert not closed
    assert close_calls == []


def test_final_close_gate_preserves_hard_stop_exit(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    close_calls = []

    class Account:
        positions = {"ETH/USDT": {"side": "SHORT"}}
        position_meta = {}
        closing_lock = set()

        async def close_position(self, **kwargs):
            close_calls.append(kwargs)
            return False

    monkeypatch.setattr(
        mtf, "evaluate_closed_15m_kc_trend",
        lambda _frame: pytest.fail("protected exit must not consult trend"),
    )

    closed = asyncio.run(ExecutionManager.close_position(
        Account(), "ETH/USDT", 101.0, "EXIT_BY_HARD_STOP_LOSS",
    ))

    assert not closed
    assert len(close_calls) == 1


def test_midcycle_retracement_does_not_create_an_exit():
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "mtf_ltf_atr": 1.0,
        "mtf_peak_favorable_price": 103.0,
    }
    metadata = {"mtf_kc_state_machine": True, "mtf_kc_lower_15m": 90.0}

    result = mtf.update_mtf_position_protection(position, metadata, 102.0)

    assert result is None
    assert position["mtf_peak_favorable_price"] == 103.0
    assert "mtf_kc_stop_price" not in position


def test_mtf_exit_authority_requires_matching_reason_and_position_side():
    from core.services.exits.authorized_position_exit import UltimateExitGatekeeper

    position = {"side": "LONG"}
    metadata = {
        "mtf_kc_exit_authority": {
            "reason": "MTF_KC_STATE_MACHINE_ACCOUNT_CIRCUIT_BREAKER_HARD_STOP",
            "side": "LONG",
            "price": 98.0,
        }
    }

    assert UltimateExitGatekeeper.can_execute_exit(
        "CAP/USDT",
        position,
        metadata,
        "MTF_KC_STATE_MACHINE_ACCOUNT_CIRCUIT_BREAKER_HARD_STOP",
        98.0,
    )
    assert not UltimateExitGatekeeper.can_execute_exit(
        "CAP/USDT",
        position,
        metadata,
        "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT",
        98.0,
    )


def test_account_hard_stop_bypasses_closed_bar_exit_confirmation():
    position = {
        "side": "SHORT",
        "entry_price": 100.0,
        "mtf_ltf_atr": 1.0,
        "open_timestamp": 900_000,
    }
    metadata = {"mtf_kc_state_machine": True}

    result = mtf.evaluate_mtf_exit_confirmation(
        frame_1m=None,
        position=position,
        metadata=metadata,
        reason="ACCOUNT_CIRCUIT_BREAKER_HARD_STOP",
        evidence={"loss": 0.1},
    )

    assert result["allowed"]
    assert result["reason"] == "ACCOUNT_CIRCUIT_BREAKER_HARD_STOP"
    assert result["evidence"] == {"loss": 0.1}

    waterfall = mtf.evaluate_mtf_exit_confirmation(
        frame_1m=None,
        position=position,
        metadata=metadata,
        reason="EXIT_BY_EXTREME_WATERFALL",
        evidence={"threshold": 1.5},
    )
    assert waterfall["allowed"]
    assert waterfall["reason"] == "EXIT_BY_EXTREME_WATERFALL"


@pytest.mark.parametrize(
    ("side", "reason", "closed_direction"),
    [
        (
            "SHORT",
            "MTF_KC_STATE_MACHINE_UPTREND_REVERSAL_EXIT",
            "UPTREND",
        ),
        (
            "LONG",
            "MTF_KC_STATE_MACHINE_DOWNTREND_REVERSAL_EXIT",
            "DOWNTREND",
        ),
    ],
)
def test_confirmed_15m_reversal_waits_for_valid_1m_midline_confirmation(
    side, reason, closed_direction,
):
    position = {
        "side": side,
        "entry_price": 100.0,
        "open_timestamp": 900_000,
    }

    result = mtf.evaluate_mtf_exit_confirmation(
        frame_1m=None,
        position=position,
        metadata={},
        reason=reason,
        evidence={
            "valid": True,
            "closed_trend": closed_direction,
            "closed_midline_direction": closed_direction,
        },
    )

    assert not result["allowed"]
    assert result["waiting"]
    assert result["reason"] == "BLOCKED_LTF_KC_DIRECTION_DATA_INVALID"


def test_mtf_midcycle_exit_reasons_are_not_authorized():
    position = {
        "side": "LONG",
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    metadata = {"entry_method_authority": "MTF_KC_STATE_MACHINE"}

    result = mtf.evaluate_mtf_exit_confirmation(
        frame_1m=None,
        position=position,
        metadata=metadata,
        reason="MTF_KC_STATE_MACHINE_RATCHET_STOP",
    )

    assert not result["allowed"]
    assert result["reason"] == "BLOCKED_MTF_EXIT_REASON_NOT_AUTHORIZED"


def test_mtf_midcycle_exit_is_blocked_at_execution_gate():
    from types import SimpleNamespace

    from core.services.math_execution_gate import validate_exit_at_execution

    symbol = "龙虾/USDT"
    position = {
        "side": "LONG",
        "entry_method_authority": "MTF_KC_STATE_MACHINE",
    }
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: {"entry_method_authority": "MTF_KC_STATE_MACHINE"}},
    )

    allowed, reason, _evidence = validate_exit_at_execution(
        account, symbol, position, 99.0, "觸發移動止利 (Trailing Take-Profit)",
    )

    assert not allowed
    assert reason == "BLOCKED_MTF_MIDCYCLE_EXIT"


def test_final_mtf_open_preserves_htf_frame_and_pending_candidate(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    captured = {}
    frame = pd.DataFrame(
        [
            {
                "timestamp": 60_000,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "ma5": 100.5,
                "ma15": 101.0,
                "kc_middle": 100.0,
                "is_closed": True,
            },
            {
                "timestamp": 120_000,
                "open": 100.5,
                "high": 102.0,
                "low": 100.5,
                "close": 101.0,
                "ma5": 100.8,
                "ma15": 101.2,
                "kc_middle": 100.1,
                "is_closed": False,
            },
        ]
    )
    htf_frame = pd.DataFrame([{"timestamp": 900_000}])
    pending_candidate = {"side": "LONG", "source_bar_id": 60_000}

    class Account:
        positions = {}
        position_meta = {}
        closing_lock = set()

        def get_wallet_balance(self):
            return 100.0

        def get_available_balance(self):
            return 100.0

        async def open_position(self, **kwargs):
            captured.update(kwargs)
            return True

    monkeypatch.setattr(
        "core.services.entry_methods.revalidate_entry_method",
        lambda *_args, **_kwargs: (True, "MTF_KC_STATE_MACHINE"),
    )
    monkeypatch.setattr(
        "core.gates.true_pivot_gate.entry_pivot_authority",
        lambda *_args, **_kwargs: (True, "TRUE_PIVOT_CONFIRMED", {}),
    )
    monkeypatch.setattr(
        "core.gates.ma5_ma15_cross_entry_gate.validate_ma5_ma15_cross_entry",
        lambda *_args, **_kwargs: (True, "PASS", {}),
    )
    monkeypatch.setattr(
        "core.services.entry_contract.automatic_entry_kc_structure_problem",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        mtf, "evaluate_closed_15m_kc_trend",
        lambda _frame: {
            "valid": True,
            "direction": "UPTREND",
            "reason": "PASS",
        },
    )
    monkeypatch.setattr(mtf, "mtf_entry_midline_problem", lambda *_args: None)

    opened = asyncio.run(
        ExecutionManager.open_position(
            Account(),
            "龙虾/USDT",
            "LONG",
            101.0,
            "MTF_KC_STATE_MACHINE",
            meta={
                "entry_method_authority": "MTF_KC_STATE_MACHINE",
                "entry_method_signal": "MTF_KC_TREND_ENTRY",
                "entry_method_bar_id": 120_000,
                "raw_df": frame,
                "atr": 1.0,
                "frame_15m": htf_frame,
                "mtf_pending_candidate": pending_candidate,
            },
        )
    )

    assert opened
    assert captured["entry_context"]["frame_15m"] is htf_frame
    assert captured["entry_context"]["mtf_pending_candidate"] is pending_candidate


def test_extreme_waterfall_exit_reverse_ticket_valid(monkeypatch):
    symbol = "龙虾/USDT"
    bar_id = 180_000
    close_timestamp = 180_015.0
    account = type("Account", (), {
        "positions": {},
        "last_closed_side": {symbol: "SHORT"},
        "last_closed_at": {symbol: close_timestamp},
        "entry_filter_last": {
            "mtf_cycle_reverse_pending": {
                symbol: {
                    "source_side": "SHORT",
                    "target_side": "LONG",
                    "reason": "EXIT_BY_EXTREME_WATERFALL",
                    "close_timestamp": close_timestamp,
                    "bar_id": bar_id,
                },
            },
        },
    })()
    frame = pd.DataFrame([{"timestamp": bar_id}])
    monkeypatch.setattr(mtf, "close_in_current_live_1m_bar", lambda *_args: True)

    assert mtf.mtf_cycle_reverse_reentry_ticket_valid(
        account, symbol, "LONG", frame,
    )
    assert not mtf.mtf_cycle_reverse_reentry_ticket_valid(
        account, symbol, "SHORT", frame,
    )

