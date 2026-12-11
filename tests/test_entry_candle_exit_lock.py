import asyncio
import time

import pandas as pd
import pytest

from core.services.exits.entry_candle_exit_lock import (
    current_candle_open_ms,
    entry_candle_exit_allowed,
    initialize_synced_position_state,
    is_entry_candle_exit_locked,
    is_entry_macro_candle_exit_locked,
)


def test_entry_candle_lock_stays_until_the_next_minute():
    entry_bar = current_candle_open_ms(1_700_000_000_000)
    position = {
        "side": "SHORT",
        "entry_price": 0.014889,
        "open_timestamp": (entry_bar + 10_000) / 1000,
        "entry_kline_open_time": entry_bar,
    }

    assert is_entry_candle_exit_locked(position, entry_bar + 59_999)
    assert not is_entry_candle_exit_locked(position, entry_bar + 60_000)


def test_macro_entry_bar_blocks_ordinary_and_profit_exits_until_5m_close():
    entry_bar = current_candle_open_ms(1_700_000_000_000) // 300_000 * 300_000
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": entry_bar + 10_000,
    }

    assert is_entry_macro_candle_exit_locked(position, entry_bar + 299_999)
    for reason in ("EXIT_BY_HTF_5M_MIDLINE_REVERSAL", "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"):
        assert not entry_candle_exit_allowed(
            position, 101.0, entry_bar + 299_999, reason,
        )

    assert not is_entry_macro_candle_exit_locked(position, entry_bar + 300_000)
    assert entry_candle_exit_allowed(
        position, 101.0, entry_bar + 300_000, "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )


def test_macro_entry_bar_keeps_account_and_market_emergency_exits():
    entry_bar = current_candle_open_ms(1_700_000_000_000)
    position = {
        "side": "SHORT",
        "entry_price": 100.0,
        "open_timestamp_ms": entry_bar + 10_000,
    }

    for reason in ("ACCOUNT_CIRCUIT_BREAKER", "EXIT_BY_EXTREME_WATERFALL"):
        assert entry_candle_exit_allowed(
            position, 110.0, entry_bar + 10_000, reason,
        )


def test_macro_entry_bar_blocks_htf_exit_but_keeps_hard_stop_authority():
    entry_bar = current_candle_open_ms(1_700_000_000_000) // 300_000 * 300_000
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": entry_bar + 10_000,
    }
    now_ms = entry_bar + 180_000

    assert not entry_candle_exit_allowed(
        position, 99.0, now_ms,
        "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )
    assert not entry_candle_exit_allowed(
        position, 101.0, now_ms, "KC_OUTER_PEAK_TURN",
    )
    assert entry_candle_exit_allowed(
        position, 98.0, now_ms, "CIRCUIT_BREAKER_HARD_SL",
    )
    assert entry_candle_exit_allowed(
        position, 99.0, now_ms, "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
    )


def test_entry_candle_lock_uses_live_frame_when_wall_clock_has_advanced():
    entry_bar = current_candle_open_ms(1_700_000_000_000)
    position = {
        "side": "SHORT",
        "entry_price": 100.0,
        "entry_kline_open_time": entry_bar,
    }
    frame = pd.DataFrame([{
        "timestamp": entry_bar,
        "is_closed": False,
    }])
    frame.attrs["timeframe_ms"] = 60_000

    assert not entry_candle_exit_allowed(
        position,
        101.5,
        entry_bar + 61_000,
        "HARD_STOP_LOSS",
        frame=frame,
    )

    frame.at[0, "is_closed"] = True
    assert not entry_candle_exit_allowed(
        position,
        101.5,
        entry_bar + 61_000,
        "HARD_STOP_LOSS",
        frame=frame,
    )
    assert entry_candle_exit_allowed(
        position,
        101.5,
        entry_bar + 300_000,
        "HARD_STOP_LOSS",
        frame=frame,
    )


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_entry_candle_allows_protective_and_manual_exits(side):
    bar_open = 1_700_000_000_000
    position = {
        "side": side,
        "entry_price": 100.0,
        "entry_kline_open_time": bar_open,
    }

    assert not entry_candle_exit_allowed(
        position, 99.9, bar_open + 10_000, "FIVE_LINES_BULLISH_EXIT",
    )
    assert entry_candle_exit_allowed(
        position, 90.0, bar_open + 10_000, "EXIT_BY_EXTREME_WATERFALL",
    )
    assert entry_candle_exit_allowed(
        position, 90.0, bar_open + 10_000, "EMERGENCY_DUMP_EXIT",
    )
    assert entry_candle_exit_allowed(
        position, 90.0, bar_open + 10_000, "EMERGENCY_EXTREME_ADVERSE_BAR",
    )
    for reason in (
        "CIRCUIT_BREAKER_HARD_SL",
        "EXIT_INITIAL_ATR_HARD_STOP",
        "HARD_STOP_LOSS",
        "ENTRY_CANDLE_STOP",
    ):
        assert not entry_candle_exit_allowed(
            position, 101.5, bar_open + 10_000, reason,
        )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 10_000,
        "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER",
    )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 10_000, "ACCOUNT_CIRCUIT_BREAKER",
    )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 10_000, "ACCOUNT_HARD_STOP",
    )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 10_000, "手動平倉", is_manual=True,
    )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 60_000, "ACCOUNT_CIRCUIT_BREAKER",
    )
    assert not entry_candle_exit_allowed(
        position, 101.5, bar_open + 60_000, "HARD_STOP_LOSS",
    )
    assert entry_candle_exit_allowed(
        position, 101.5, bar_open + 300_000, "HARD_STOP_LOSS",
    )


def test_position_hard_stop_is_disabled_while_account_breaker_remains_separate():
    from types import SimpleNamespace

    from core.services.exits.hard_stop_service import (
        POSITION_HARD_STOPS_ENABLED,
        enforce_hard_stop,
        hard_stop_reason,
    )

    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "sl": 98.0,
    }
    assert POSITION_HARD_STOPS_ENABLED is False
    assert hard_stop_reason(position, 97.0) is None
    assert not asyncio.run(enforce_hard_stop(
        SimpleNamespace(positions={"LOBSTER/USDT": position}),
        "LOBSTER/USDT",
        97.0,
    ))


def test_new_exchange_position_resets_only_prior_exit_tracking():
    metadata = {
        "highest_price": 105.0,
        "lowest_price": 95.0,
        "highest_pnl_pct": 0.05,
        "breakeven_locked": True,
        "peak_trailing_state": {"peak": 105.0},
        "lobster_intrabar_exit_state_v1": {"pending_reason": "STALE"},
        "sl": 98.0,
        "initial_sl": 97.0,
    }
    entry = 0.014889
    observed_at_ms = 1_700_000_025_000

    entry_bar = initialize_synced_position_state(
        metadata,
        side="SHORT",
        entry_price=entry,
        observed_at_ms=observed_at_ms,
        state_keys=("peak_trailing_state", "sl", "initial_sl"),
    )

    assert entry_bar == current_candle_open_ms(observed_at_ms)
    assert metadata["entry_kline_open_time"] == entry_bar
    assert metadata["open_timestamp"] == observed_at_ms / 1000
    assert metadata["highest_price"] == entry
    assert metadata["lowest_price"] == entry
    assert metadata["highest_pnl_pct"] == 0.0
    assert metadata["breakeven_locked"] is False
    assert "peak_trailing_state" not in metadata
    assert "lobster_intrabar_exit_state_v1" not in metadata
    assert metadata["sl"] == 98.0
    assert metadata["initial_sl"] == 97.0


def test_testnet_account_close_boundary_blocks_strategy_exit_in_entry_bar(monkeypatch):
    from core import config
    from core.testnet_account import BinanceTestnetAccount

    monkeypatch.setattr(config, "TRADING_ENABLED", True)
    monkeypatch.setattr(config, "DRY_RUN", False)
    entry_bar = current_candle_open_ms(time.time() * 1000)
    frame = pd.DataFrame([{
        "timestamp": entry_bar,
        "is_closed": False,
    }])
    frame.attrs["timeframe_ms"] = 60_000
    monkeypatch.setattr(
        "core.testnet_account.time.time",
        lambda: (entry_bar + 61_000) / 1000,
    )
    account = object.__new__(BinanceTestnetAccount)
    account.positions = {
        "LOBSTER/USDT": {
            "side": "SHORT",
            "entry_price": 0.014889,
            "qty": 1.0,
            "entry_kline_open_time": entry_bar,
        },
    }
    account.position_meta = {}
    account.closing_lock = set()
    account._channel_exit_frames = {"LOBSTER/USDT": frame}
    account.log = lambda *_args, **_kwargs: None

    closed = asyncio.run(account.close_position(
        "LOBSTER/USDT",
        0.01489,
        "FIVE_LINES_BULLISH_EXIT",
        is_manual=True,
    ))

    assert not closed
    assert "LOBSTER/USDT" in account.positions


@pytest.mark.parametrize("reason", ["ACCOUNT_CIRCUIT_BREAKER", "HARD_STOP_LOSS"])
def test_paper_account_close_blocks_hard_stop_in_entry_bar(monkeypatch, reason):
    from core.paper_account import PaperAccount

    entry_bar = current_candle_open_ms(time.time() * 1000)
    frame = pd.DataFrame([{
        "timestamp": entry_bar,
        "is_closed": False,
    }])
    frame.attrs["timeframe_ms"] = 60_000
    monkeypatch.setattr(
        "core.paper_account.time.time",
        lambda: (entry_bar + 61_000) / 1000,
    )
    account = object.__new__(PaperAccount)
    account.positions = {
        "LOBSTER/USDT": {
            "side": "SHORT",
            "entry_price": 100.0,
            "qty": 1.0,
            "open_timestamp": (entry_bar + 5_000) / 1000,
        },
    }
    account.position_meta = {}
    account.closing_lock = set()
    account._step4_close_in_progress = set()
    account._channel_exit_frames = {"LOBSTER/USDT": frame}
    account.log = lambda *_args, **_kwargs: None

    closed = asyncio.run(
        account.close_position("LOBSTER/USDT", 101.0, reason),
    )

    assert not closed
    assert "LOBSTER/USDT" in account.positions


def test_realtime_profit_exit_skips_entry_bar_strategy_evaluation(monkeypatch):
    from core.services.exits import realtime_profit_exit

    now_ms = time.time() * 1000
    entry_bar = current_candle_open_ms(now_ms)

    class Account:
        def __init__(self):
            self.positions = {
                "LOBSTER/USDT": {
                    "side": "SHORT",
                    "entry_price": 0.014889,
                    "open_timestamp": now_ms / 1000,
                    "entry_kline_open_time": entry_bar,
                    "qty": 1.0,
                },
            }
            self.position_meta = {}
            self.closed = []
            self.logs = []

        def log(self, message, *_args):
            self.logs.append(message)

        async def close_position(self, *args, **kwargs):
            self.closed.append((args, kwargs))
            return True

    class Engine:
        is_running = True
        _channel_exit_frames = {}

        def __init__(self):
            self.account = Account()

    engine = Engine()
    monkeypatch.setattr(
        realtime_profit_exit, "enforce_hard_stop",
        lambda *_args: asyncio.sleep(0, result=False),
    )

    closed = asyncio.run(
        realtime_profit_exit.enforce_realtime_profit_exit(
            engine, "LOBSTER/USDT", 0.01489, now_ms,
        )
    )

    assert not closed
    assert engine.account.closed == []
    assert any("ENTRY_CANDLE_EXIT_LOCK" in message for message in engine.account.logs)


def test_realtime_profit_exit_allows_verified_entry_bar_waterfall(monkeypatch):
    from core.services.exits import realtime_profit_exit

    now_ms = time.time() * 1000
    entry_bar = current_candle_open_ms(now_ms)

    class Account:
        def __init__(self):
            self.positions = {
                "LOBSTER/USDT": {
                    "side": "SHORT",
                    "entry_price": 100.0,
                    "open_timestamp": now_ms / 1000,
                    "entry_kline_open_time": entry_bar,
                    "qty": 1.0,
                },
            }
            self.position_meta = {}
            self.closed = []
            self.logs = []

        def log(self, message, *_args):
            self.logs.append(message)

        async def close_position(self, *args, **kwargs):
            self.closed.append((args, kwargs))
            return True

    class Engine:
        is_running = True
        _channel_exit_frames = {"LOBSTER/USDT": object()}

        def __init__(self):
            self.account = Account()

    engine = Engine()
    monkeypatch.setattr(
        "core.services.exits.abnormal_candle_exit.live_adverse_waterfall_evidence",
        lambda *_args: {"body_atr": 1.5},
    )
    closed = asyncio.run(
        realtime_profit_exit.enforce_realtime_profit_exit(
            engine, "LOBSTER/USDT", 101.5, now_ms,
        )
    )

    assert closed
    assert engine.account.closed[0][0][2] == "EXIT_BY_EXTREME_WATERFALL"
    assert any("ENTRY_CANDLE_WATERFALL_EXIT" in message for message in engine.account.logs)
