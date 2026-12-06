"""Isolated 1m KC extension gate tests for Lobster and 1000PEPE."""

import math
import time

import pandas as pd
import pytest

from core.gates.htf_regime_gate import evaluate_htf_regime_entry_gate


TARGETS = ("龙虾/USDT", "1000PEPE/USDT")


def _closed_frame(rows, timeframe_ms):
    frame = pd.DataFrame(rows)
    frame.attrs.update(
        timeframe_ms=timeframe_ms,
        snapshot_ms=time.time() * 1000.0,
        is_closed_only=True,
    )
    return frame


def _frames(symbol, side, *, extension=2.0, ma5_distance=0.5):
    now_ms = time.time() * 1000.0
    stamp_1m = math.floor(now_ms / 60_000) * 60_000 - 60_000
    rail = 1.0 if side == "LONG" else 4.0
    price = rail + extension if side == "LONG" else rail - extension
    ma5 = price - ma5_distance if side == "LONG" else price + ma5_distance
    slope = 0.1 if side == "LONG" else -0.1
    lower = 0.1 if side == "LONG" else 4.0
    upper = 1.0 if side == "LONG" else 5.0
    frame_1m = _closed_frame([
        {"timestamp": stamp_1m - 60_000, "open": price, "high": price,
         "low": price, "close": price, "ma5": ma5 - slope,
         "kc_upper": upper, "kc_lower": lower, "atr": 1.0},
        {"timestamp": stamp_1m, "open": price, "high": price,
         "low": price, "close": price, "ma5": ma5,
         "kc_upper": upper, "kc_lower": lower, "atr": 1.0},
    ], 60_000)
    frame_1m["is_closed"] = True

    if side == "LONG":
        close, fast, slow = 112.0, 110.0, 105.0
        mid_now, mid_prev = 110.0, 109.0
    else:
        close, fast, slow = 88.0, 90.0, 95.0
        mid_now, mid_prev = 90.0, 91.0
    stamps_15m = (math.floor(now_ms / 900_000) * 900_000 - 1_800_000,
                  math.floor(now_ms / 900_000) * 900_000 - 900_000)
    frame_15m = _closed_frame([
        {"timestamp": stamps_15m[0], "open": close, "high": close,
         "low": close, "close": close, "ema20": mid_prev,
         "ma15": fast - (0.1 if side == "LONG" else -0.1), "ema40": slow,
         "kc_middle": mid_prev, "kc_upper": mid_prev + 10.0,
         "kc_lower": mid_prev - 10.0, "atr": 1.0},
        {"timestamp": stamps_15m[1], "open": close, "high": close,
         "low": close, "close": close, "ema20": mid_now,
         "ma15": fast, "ema40": slow, "kc_middle": mid_now,
         "kc_upper": mid_now + 10.0, "kc_lower": mid_now - 10.0,
         "atr": 1.0},
    ], 900_000)
    frame_15m["is_closed"] = True
    frame_5m = _closed_frame([
        {"timestamp": 300_000, "open": close, "high": close, "low": close,
         "close": close, "kc_middle": mid_prev, "kc_upper": mid_prev + 10,
         "kc_lower": mid_prev - 10, "atr": 1.0},
        {"timestamp": 600_000, "open": close, "high": close, "low": close,
         "close": close, "kc_middle": mid_now, "kc_upper": mid_now + 10,
         "kc_lower": mid_now - 10, "atr": 1.0},
    ], 300_000)
    frame_5m["is_closed"] = True
    return frame_15m, frame_5m, frame_1m, price, now_ms


@pytest.mark.parametrize("symbol", TARGETS)
@pytest.mark.parametrize("side", ("LONG", "SHORT"))
@pytest.mark.parametrize(
    ("extension", "allowed", "tier"),
    ((2.0, True, "NORMAL"), (math.nextafter(2.0, math.inf), True, "WARNING"),
     (2.5, True, "WARNING"), (math.nextafter(2.5, math.inf), False, None)),
)
def test_extension_boundaries_are_symmetric(symbol, side, extension, allowed, tier):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(
        symbol, side, extension=extension,
    )
    result, reason, details = evaluate_htf_regime_entry_gate(
        side, frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert result is allowed, reason
    if allowed:
        assert details["kc_extension_tier"] == tier
        assert details["kc_extension_atr"] == pytest.approx(extension)
    else:
        assert reason == "LOBSTER_PEPE_KC_EXTENSION_BLOCKED"


@pytest.mark.parametrize("symbol", TARGETS)
@pytest.mark.parametrize("side", ("LONG", "SHORT"))
def test_ma5_direction_and_distance_are_mandatory(symbol, side):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(
        symbol, side, extension=2.2, ma5_distance=1.01,
    )
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        side, frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_MA5_DISTANCE_EXCEEDED"

    frame_1m.loc[frame_1m.index[-1], "ma5"] -= 1.0 if side == "LONG" else -1.0
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        side, frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_MA5_OPPOSITE_DIRECTION"


@pytest.mark.parametrize("symbol", TARGETS)
@pytest.mark.parametrize("side", ("LONG", "SHORT"))
def test_quote_must_remain_on_directional_side_of_ma5(symbol, side):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(
        symbol, side, extension=2.0,
    )
    ma5 = price + 0.2 if side == "LONG" else price - 0.2
    frame_1m.loc[frame_1m.index[-2], "ma5"] = ma5 - 0.1 if side == "LONG" else ma5 + 0.1
    frame_1m.loc[frame_1m.index[-1], "ma5"] = ma5
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        side, frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_MA5_PRICE_SIDE_MISMATCH"


@pytest.mark.parametrize("symbol", TARGETS)
def test_stale_quote_and_invalid_atr_fail_closed(symbol):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(symbol, "LONG")
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0 - 6.0,
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_STALE_QUOTE"

    # Minor exchange clock aheadness (~250ms) must not falsely reject live quotes.
    allowed_skew, reason_skew, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=time.time() + 0.25,
    )
    assert allowed_skew, reason_skew

    frame_1m.loc[frame_1m.index[-1], "atr"] = 0.0
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=time.time(),
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_1M_INDICATORS_INVALID"


@pytest.mark.parametrize("symbol", TARGETS)
def test_htf_gate_and_1m_rail_remain_authoritative(symbol):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(symbol, "LONG")
    # 15m rails may change, but the extension remains derived from the 1m rail.
    frame_15m.loc[frame_15m.index[-1], "kc_upper"] *= 4.0
    allowed, _, details = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert allowed
    assert details["kc_extension_atr"] == pytest.approx(2.0)

    if symbol == "龙虾/USDT":
        frame_15m.loc[frame_15m.index[-1], "close"] = 100.0
        frame_15m.loc[frame_15m.index[-1], "ema20"] = 110.0
    else:
        frame_15m.loc[frame_15m.index[-1], "ema40"] = 115.0
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=quote_ts / 1000.0,
    )
    assert not allowed
    assert "中性" in reason or "震盪" in reason


@pytest.mark.parametrize("symbol", TARGETS)
def test_missing_kc_and_stale_indicator_snapshot_fail_closed(symbol):
    frame_15m, frame_5m, frame_1m, price, quote_ts = _frames(symbol, "LONG")
    frame_1m.loc[frame_1m.index[-1], "kc_upper"] = float("nan")
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=time.time(),
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_1M_INDICATORS_UNAVAILABLE"

    frame_1m.loc[frame_1m.index[-1], "kc_upper"] = 1.0
    frame_1m.attrs["snapshot_ms"] = time.time() * 1000.0 - 181_000.0
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, frame_5m, frame_1m, price, symbol,
        current_price_timestamp=time.time(),
    )
    assert not allowed
    assert reason == "LOBSTER_PEPE_1M_INDICATORS_STALE"


@pytest.mark.parametrize("symbol", ("CAP/USDT", "PEPE/USDT"))
def test_other_coin_keeps_legacy_room_gate(symbol):
    frame_15m = pd.DataFrame([
        {"timestamp": 900_000, "close": 110.0, "ma15": 109.0, "ema40": 105.0,
         "kc_middle": 109.0, "kc_upper": 111.0, "kc_lower": 107.0, "atr": 1.0},
        {"timestamp": 1_800_000, "close": 112.0, "ma15": 110.0, "ema40": 105.0,
         "kc_middle": 110.0, "kc_upper": 112.0, "kc_lower": 108.0, "atr": 1.0},
    ])
    frame_15m.attrs.update(timeframe_ms=900_000, is_closed_only=True)
    allowed, reason, _ = evaluate_htf_regime_entry_gate(
        "LONG", frame_15m, current_price=111.99, symbol=symbol,
    )
    assert not allowed
    assert "天花板追多" in reason
