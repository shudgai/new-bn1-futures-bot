import asyncio

import pandas as pd
import pytest

from core.gates.holding_protection_gate import (
    HoldingProtectionExitGate,
    confirmed_midline_reversal_evidence,
)
from core.gates.pipeline import entry_market_structure_problem
from core.services.candle_data import kc_midline_exit_hold_evidence
from core.services.execution_manager import ExecutionManager
from core.services import symbol_runner
from core.services.paper_entry_guard import (
    paper_entry_precondition,
    paper_short_entry_problem,
)
from core.services.strategies.outer_strategy import resolve_kc_direction


def _entry_frame(side, quote, *, opening=None, ma5=None, ma15=None):
    middle, upper, lower = 100.0, 110.0, 90.0
    if side == "SHORT":
        middle, upper, lower = 100.0, 110.0, 90.0
        opening = 100.5 if opening is None else opening
        ma5 = 99.0 if ma5 is None else ma5
        ma15 = 100.0 if ma15 is None else ma15
    else:
        opening = 99.5 if opening is None else opening
        ma5 = 101.0 if ma5 is None else ma5
        ma15 = 100.0 if ma15 is None else ma15
    rows = [
        {
            "timestamp": (index + 1) * 60_000,
            "is_closed": index < 9,
            "open": opening,
            "high": max(opening, quote),
            "low": min(opening, quote),
            "close": quote,
            "kc_upper": upper,
            "kc_middle": middle,
            "kc_lower": lower,
            "ma5": ma5,
            "ma15": ma15,
            "atr": 1.0,
        }
        for index in range(10)
    ]
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    return frame


@pytest.mark.parametrize(
    "side,quote,expected",
    [
        ("LONG", 105.0, None),
        ("LONG", 105.01, "INSUFFICIENT_UPPER_SPACE"),
        ("SHORT", 95.0, None),
        ("SHORT", 94.99, "INSUFFICIENT_LOWER_SPACE"),
    ],
)
def test_entry_space_firewall_is_symmetric_and_inclusive_at_25_percent(
    side, quote, expected,
):
    frame = _entry_frame(side, quote)
    # Keep this fixture below the 0.7 ATR high-momentum threshold so it tests
    # the normal 25% room rule rather than the intentional 15% exception.
    frame.loc[:, "atr"] = 10.0

    assert entry_market_structure_problem(frame, quote, side) == expected


@pytest.mark.parametrize(
    "side,quote,opening,ma5,ma15,expected",
    [
        ("LONG", 99.0, 99.5, 99.0, 100.0, "BEAR_TREND_NO_LONG"),
        ("SHORT", 101.0, 100.5, 101.0, 100.0, "BULL_TREND_NO_SHORT"),
        ("LONG", 102.0, 99.5, 101.0, 100.0, None),
        ("SHORT", 98.0, 100.5, 99.0, 100.0, None),
    ],
)
def test_entries_block_countertrend_and_require_current_midline_cross(
    side, quote, opening, ma5, ma15, expected,
):
    frame = _entry_frame(
        side, quote, opening=opening, ma5=ma5, ma15=ma15,
    )

    assert entry_market_structure_problem(frame, quote, side) == expected


@pytest.mark.parametrize(
    "side,quote,opening",
    [
        ("LONG", 102.0, 99.5),
        ("SHORT", 98.0, 100.5),
    ],
)
def test_closed_midline_cross_cannot_authorize_late_entry(side, quote, opening):
    frame = _entry_frame(side, quote, opening=opening)
    frame.loc[frame.index[-1], "is_closed"] = True

    assert entry_market_structure_problem(
        frame, quote, side,
    ) == "KC_MIDLINE_ENTRY_REQUIRES_LIVE_CANDLE"


@pytest.mark.parametrize(
    "slope,price,middle,ma5,ma15,expected",
    [
        (-0.01, 100.0, 100.0, 99.0, 100.0, "DOWN"),
        (0.01, 100.0, 100.0, 101.0, 100.0, "UP"),
    ],
)
def test_channel_direction_follows_kc_midline_slope_not_ma_alignment(
    slope, price, middle, ma5, ma15, expected,
):
    assert resolve_kc_direction(
        slope, price, middle, ma5, ma15, atr=10.0,
    ) == expected


def test_channel_direction_does_not_allow_ma_alignment_to_reverse_kc_slope():
    assert resolve_kc_direction(
        -0.01, 101.0, 100.0, 102.0, 101.0, atr=10.0,
    ) == "DOWN"
    assert resolve_kc_direction(
        0.01, 99.0, 100.0, 98.0, 99.0, atr=10.0,
    ) == "UP"


def _closed_exit_frame(side, close, middle, ma15):
    rows = []
    for index in range(3):
        rows.append({
            "timestamp": (index + 1) * 60_000,
            "is_closed": True,
            "open": close + 0.1 if side == "LONG" else close - 0.1,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "kc_middle": middle,
            "kc_upper": middle + 3.0,
            "kc_lower": middle - 3.0,
            "ma15": ma15,
            "atr": 1.0,
            "ma5": close,
        })
    return pd.DataFrame(rows)


@pytest.mark.parametrize(
    "side,close,middle,ma15,should_exit",
    [
        ("LONG", 99.0, 100.0, 98.0, True),
        ("LONG", 100.1, 100.0, 101.0, False),
        ("SHORT", 101.0, 100.0, 102.0, True),
        ("SHORT", 99.9, 100.0, 99.0, False),
    ],
)
def test_soft_exit_evidence_uses_only_closed_kc_middle_not_ma15(
    side, close, middle, ma15, should_exit,
):
    frame = _closed_exit_frame(side, close, middle, ma15)

    evidence = confirmed_midline_reversal_evidence(frame, side)

    assert (evidence is not None) is should_exit


@pytest.mark.parametrize(
    "side,opening,close,middle",
    [
        ("LONG", 98.0, 99.0, 100.0),
        ("SHORT", 102.0, 101.0, 100.0),
    ],
)
def test_midline_close_without_adverse_body_does_not_authorize_exit(
    side, opening, close, middle,
):
    frame = _closed_exit_frame(side, close, middle, ma15=middle)
    frame.loc[frame.index[-1], "open"] = opening

    assert confirmed_midline_reversal_evidence(frame, side) is None


@pytest.mark.parametrize(
    "side,reason,close,middle",
    [
        ("LONG", "EXIT_BY_VERIFIED_FRACTAL_PEAK", 100.1, 100.0),
        ("SHORT", "EXIT_BY_VERIFIED_FRACTAL_VALLEY", 99.9, 100.0),
    ],
)
def test_ma_or_pivot_exit_is_rejected_while_closed_price_holds_midline(
    side, reason, close, middle,
):
    frame = _closed_exit_frame(side, close, middle, ma15=middle)
    position = {"side": side, "entry_price": 100.0, "open_timestamp": 1.0}

    allowed, _, _ = HoldingProtectionExitGate.validate_exit(
        position, frame, close, reason,
    )

    assert not allowed


def _holding_frame(side, close, previous_middle=100.0, middle=100.0):
    opening = close + 0.1 if side == "LONG" else close - 0.1
    rows = [
        {
            "timestamp": timestamp,
            "is_closed": is_closed,
            "open": opening,
            "high": max(opening, close) + (
                10.0 if not is_closed and side == "SHORT" else 1.0
            ),
            "low": min(opening, close) - (
                10.0 if not is_closed and side == "LONG" else 1.0
            ),
            "close": close,
            "kc_middle": kc_middle,
        }
        for timestamp, is_closed, kc_middle in (
            (60_000, True, previous_middle),
            (120_000, True, middle),
            (180_000, False, middle),
        )
    ]
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    return frame


@pytest.mark.parametrize(
    "side,close",
    [("LONG", 105.0), ("SHORT", 95.0)],
)
def test_live_wick_across_midline_does_not_release_holding_guard(side, close):
    frame = _holding_frame(side, close)

    evidence = kc_midline_exit_hold_evidence(frame, side)

    assert evidence["valid"] is True
    assert evidence["hold"] is True
    assert evidence["kc_direction_unchanged"] is True


@pytest.mark.parametrize(
    "side,midlines,should_hold",
    [
        ("LONG", [100.0, 99.0, 98.0], False),
        ("LONG", [100.0, 99.0, 99.5], True),
        ("SHORT", [100.0, 101.0, 102.0], False),
        ("SHORT", [100.0, 101.0, 100.5], True),
    ],
)
def test_paper_exit_requires_two_consecutive_adverse_midline_slopes(
    side, midlines, should_hold,
):
    rows = [
        {
            "timestamp": (index + 1) * 60_000,
            "is_closed": True,
            "close": 105.0 if side == "LONG" else 95.0,
            "kc_middle": value,
        }
        for index, value in enumerate(midlines)
    ]
    rows.append({
        "timestamp": 240_000,
        "is_closed": False,
        "close": rows[-1]["close"],
        "kc_middle": midlines[-1],
    })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000

    evidence = kc_midline_exit_hold_evidence(frame, side, slope_only=True)

    assert evidence["valid"] is True
    assert evidence["hold"] is should_hold


@pytest.mark.parametrize(
    "problem,expected",
    [
        (
            "PAPER_CORE_THREE_LINE_DATA_INSUFFICIENT",
            (False, "PAPER_CORE_THREE_LINE_DATA_INSUFFICIENT"),
        ),
        ("BLOCKED_CORE_THREE_LINE_CHOP", (False, "BLOCKED_CORE_THREE_LINE_CHOP")),
        (None, (True, "AUTHORIZED_NON_CONSOLIDATING_MARKET")),
    ],
)
def test_paper_entry_precondition_uses_core_three_line_market_validation(
    monkeypatch, problem, expected,
):
    from core.services import paper_dual_trend_policy

    calls = []

    def classify(frame):
        calls.append(frame)
        return problem

    monkeypatch.setattr(
        paper_dual_trend_policy, "paper_core_three_line_market_problem", classify
    )
    frame = object()

    assert paper_entry_precondition(frame) == expected
    assert calls == [frame]


@pytest.mark.parametrize(
    "middle_step,close,opening,reason,expected",
    [
        (0.0, 99.0, 100.0, "TREND_SHORT", "BLOCKED_SHORT_KC_MIDLINE_NOT_FALLING"),
        (-0.1, 100.1, 100.2, "TREND_SHORT", "BLOCKED_SHORT_CLOSED_BAR_NOT_BELOW_MA15"),
        (-0.1, 99.0, 98.9, "TREND_SHORT", "BLOCKED_SHORT_CLOSED_BAR_NOT_BEARISH"),
        (-0.1, 99.0, 100.0, "TRUE_PIVOT_FLIP_SHORT", "BLOCKED_SHORT_PIVOT_NOT_CONFIRMED"),
        (-0.1, 99.0, 100.0, "TREND_SHORT", None),
    ],
)
def test_paper_short_final_gate_requires_trend_ma15_bearish_and_valid_pivot_route(
    middle_step, close, opening, reason, expected,
):
    rows = []
    for index in range(16):
        middle = 101.0 + index * middle_step
        rows.append({
            "timestamp": (index + 1) * 60_000,
            "is_closed": True,
            "open": opening,
            "high": max(opening, close) + 0.2,
            "low": min(opening, close) - 0.2,
            "close": close,
            "ma15": 100.0,
            "kc_middle": middle,
        })
    rows.append({
        **rows[-1],
        "timestamp": 1_020_000,
        "is_closed": False,
        "open": 100.0,
        "close": 99.0,
    })
    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000

    assert paper_short_entry_problem(frame, 98.0, reason) == expected


def test_paper_trading_flag_is_a_live_order_kill_switch(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "PAPER_TRADING", True)
    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)

    assert config.is_live_trading_allowed() is False


@pytest.mark.parametrize(
    "side,reason,close",
    [
        ("LONG", "EXIT_BY_VERIFIED_FRACTAL_PEAK", 105.0),
        ("LONG", "RATCHET_BREAKEVEN_LOCK", 105.0),
        ("SHORT", "EXIT_BY_VERIFIED_FRACTAL_VALLEY", 95.0),
        ("SHORT", "RATCHET_BREAKEVEN_LOCK", 95.0),
    ],
)
def test_ordinary_exit_is_vetoed_when_close_and_kc_direction_hold(
    side, reason, close,
):
    frame = _holding_frame(side, close)
    position = {"side": side, "entry_price": 100.0, "open_timestamp": 1.0}

    allowed, veto_reason, details = HoldingProtectionExitGate.validate_exit(
        position, frame, close, reason,
    )

    assert allowed is False
    assert veto_reason == "VETO_KC_MIDLINE_NOT_CROSSED_AND_TREND_UNCHANGED"
    assert details["kc_midline_hold_evidence"]["hold"] is True


@pytest.mark.parametrize(
    "side,close,previous_middle,middle",
    [
        ("LONG", 99.0, 100.0, 100.0),
        ("LONG", 101.0, 100.0, 99.0),
        ("SHORT", 101.0, 100.0, 100.0),
        ("SHORT", 99.0, 100.0, 101.0),
    ],
)
def test_midline_cross_or_kc_direction_change_releases_only_new_hold_veto(
    side, close, previous_middle, middle,
):
    evidence = kc_midline_exit_hold_evidence(
        _holding_frame(side, close, previous_middle, middle), side,
    )

    assert evidence["valid"] is True
    assert evidence["hold"] is False


def test_hard_stop_remains_authorized_while_kc_trend_and_close_hold():
    frame = _holding_frame("LONG", 105.0)
    position = {"side": "LONG", "entry_price": 100.0, "open_timestamp": 1.0}

    allowed, reason, _ = HoldingProtectionExitGate.validate_exit(
        position, frame, 105.0, "EXIT_BY_CIRCUIT_BREAKER_HARD_SL",
    )

    assert allowed is True
    assert reason == "EXIT_BY_CIRCUIT_BREAKER_HARD_SL"


def test_execution_manager_does_not_dispatch_ordinary_exit_during_holding_state():
    class Account:
        def __init__(self):
            self.positions = {
                "BTC/USDT": {
                    "side": "LONG",
                    "entry_price": 100.0,
                    "qty": 1.0,
                },
            }
            self.position_meta = {}
            self.closing_lock = set()
            self.close_called = False

        async def close_position(self, **_kwargs):
            self.close_called = True
            return True

    account = Account()
    result = asyncio.run(
        ExecutionManager.close_position(
            account,
            "BTC/USDT",
            105.0,
            "EXIT_BY_PULLBACK",
            {"raw_df": _holding_frame("LONG", 105.0)},
        )
    )

    assert result is False
    assert account.close_called is False


def test_dual_tf_runner_does_not_bypass_kc_holding_guard(monkeypatch):
    class Account:
        def __init__(self):
            self.positions = {
                "BTC/USDT": {
                    "side": "LONG",
                    "entry_price": 100.0,
                    "amount": 1.0,
                },
            }
            self.position_meta = {"BTC/USDT": {}}
            self.trades = []
            self.last_closed_at = {}
            self.last_closed_side = {}
            self.last_closed_price = {}
            self.close_called = False

        async def close_position(self, *_args, **_kwargs):
            self.close_called = True
            return True

        def log(self, *_args, **_kwargs):
            pass

    class Engine:
        def __init__(self):
            self.account = Account()
            self.tickers = {"BTC/USDT": 105.0}

        async def fetch_klines(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(
        symbol_runner.TrendHoldingAndExitManager,
        "evaluate_exit",
        staticmethod(lambda **_kwargs: (True, "EXIT_BY_PULLBACK", {})),
    )
    engine = Engine()
    frame = _holding_frame("LONG", 105.0)

    asyncio.run(
        symbol_runner.process_single_symbol_runner(
            engine,
            "BTC/USDT",
            1,
            None,
            False,
            exit_frame=frame,
            exit_quote=105.0,
        )
    )

    assert engine.account.close_called is False
    assert "BTC/USDT" in engine.account.positions


def test_wild_swing_runner_skips_step4_after_paper_midline_hold(monkeypatch):
    from core.paper_account import PaperAccount

    calls = {"step4": 0}

    async def mark_paper_hold(**_kwargs):
        account._kc_midline_hold_this_cycle.add("LOBSTER/USDT")

    async def step4_called(*_args, **_kwargs):
        calls["step4"] += 1

    account = PaperAccount()

    class Engine:
        def __init__(self):
            self.account = account

    monkeypatch.setattr(
        ExecutionManager,
        "process_symbol_pipeline",
        mark_paper_hold,
    )
    monkeypatch.setattr(symbol_runner, "_run_step4_dry_run_pipeline", step4_called)

    result = asyncio.run(
        symbol_runner._process_wild_swing_symbol(
            Engine(),
            "LOBSTER/USDT",
            _holding_frame("LONG", 105.0),
            105.0,
            daily_halt=False,
            exit_only=False,
        )
    )

    assert result == ([], [])
    assert calls["step4"] == 0
    assert "LOBSTER/USDT" not in account._kc_midline_hold_this_cycle


def test_realtime_pivot_path_holds_while_close_and_kc_direction_are_unchanged(
    monkeypatch,
):
    from core.services.exits import realtime_profit_exit, strict_true_pivot

    class Account:
        def __init__(self, position):
            self.positions = {"LOBSTER/USDT": position}
            self.position_meta = {}
            self.close_called = False

        def log(self, *_args):
            pass

        def save_state(self):
            pass

        async def close_position(self, *_args, **_kwargs):
            self.close_called = True
            return True

    class Engine:
        is_running = True

    now_ms = 1_800_000_000_000
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "open_timestamp": (now_ms - 60_000) / 1_000,
        "entry_mode": "CHANNEL_SWING",
    }
    account = Account(position)
    engine = Engine()
    engine.account = account
    engine._channel_exit_frames = {
        "LOBSTER/USDT": _holding_frame("LONG", 105.0),
    }
    monkeypatch.setattr(
        realtime_profit_exit,
        "enforce_hard_stop",
        lambda *_args: asyncio.sleep(0, result=False),
    )
    monkeypatch.setattr(
        strict_true_pivot,
        "profitable_true_pivot_exit",
        lambda *_args, **_kwargs: ("EXIT_BY_CONFIRMED_TRUE_PEAK_PIVOT", {}),
    )
    monkeypatch.setattr(realtime_profit_exit.time, "time", lambda: now_ms / 1_000)

    result = asyncio.run(
        realtime_profit_exit.enforce_realtime_profit_exit(
            engine, "LOBSTER/USDT", 105.0, now_ms,
        )
    )

    assert result is False
    assert account.close_called is False
