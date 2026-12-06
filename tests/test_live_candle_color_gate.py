import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.services.entry_contract import entry_candle_color_problem


def _live_frame(opening, close, *, is_closed=False):
    now_ms = time.time() * 1000
    timestamp = int(now_ms // 60_000) * 60_000
    frame = pd.DataFrame([{
        "timestamp": timestamp,
        "is_closed": is_closed,
        "open": opening,
        "high": max(opening, close),
        "low": min(opening, close),
        "close": close,
    }])
    frame.attrs.update({
        "entry_finality_verified": True,
        "timeframe_ms": 60_000,
        "snapshot_ms": now_ms,
    })
    return frame


@pytest.mark.parametrize(
    ("side", "opening", "quote", "expected"),
    [
        ("LONG", 100.0, 99.0, "BLOCKED_LONG_ON_BEARISH_CANDLE"),
        ("SHORT", 100.0, 101.0, "BLOCKED_SHORT_ON_BULLISH_CANDLE"),
        ("LONG", 100.0, 101.0, None),
        ("SHORT", 100.0, 99.0, None),
    ],
)
def test_live_quote_candle_color_is_directional(side, opening, quote, expected):
    frame = _live_frame(opening, quote)

    assert entry_candle_color_problem(frame, quote, side) == expected


def test_candle_color_gate_rejects_closed_or_stale_live_data():
    closed_frame = _live_frame(100.0, 101.0, is_closed=True)
    assert entry_candle_color_problem(
        closed_frame, 101.0, "LONG",
    ) == "BLOCKED_ACTIVE_LIVE_CANDLE_UNAVAILABLE"

    stale_frame = _live_frame(100.0, 101.0)
    stale_frame.attrs["snapshot_ms"] -= 181_000
    assert entry_candle_color_problem(
        stale_frame, 101.0, "LONG",
    ) == "BLOCKED_ACTIVE_LIVE_CANDLE_UNAVAILABLE"


def test_final_mtf_revalidation_does_not_skip_live_candle_color():
    from core.services.entry_methods import revalidate_entry_method

    allowed, reason = revalidate_entry_method(
        _live_frame(100.0, 99.0),
        symbol="龙虾/USDT",
        side="LONG",
        quote=99.0,
        context={"entry_method_authority": "MTF_KC_STATE_MACHINE"},
        final_submission=True,
    )

    assert allowed is False
    assert reason == "BLOCKED_LONG_ON_BEARISH_CANDLE"


def test_execution_manager_rejects_red_live_candle_before_pivot_authority(monkeypatch):
    from core.services.execution_manager import ExecutionManager

    symbol = "LIVE-COLOR-TEST/USDT"
    monkeypatch.setattr(ExecutionManager, "_last_open_error", {})
    account = SimpleNamespace(
        positions={},
        position_meta={},
        _channel_exit_frames={symbol: _live_frame(100.0, 99.0)},
    )

    opened = asyncio.run(ExecutionManager.open_position(
        account, symbol, "LONG", 99.0, "OPEN_LONG",
        meta={"entry_method_authority": "MTF_KC_STATE_MACHINE"},
    ))

    assert opened is False
    assert ExecutionManager._last_open_error[symbol] == (
        "BLOCKED_LONG_ON_BEARISH_CANDLE"
    )
