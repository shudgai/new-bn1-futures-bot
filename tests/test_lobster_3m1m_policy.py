from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.models.trading_types import Side


def _df(rows: list[dict], timeframe_ms: int) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame.attrs.update({"timeframe_ms": timeframe_ms, "is_closed_only": True, "trusted_closed": True})
    return frame


def _bar(ts: int, op: float, cl: float, mid: float, *, is_closed: bool = True) -> dict:
    return {
        "timestamp": ts,
        "open": op,
        "high": max(op, cl) + 0.1,
        "low": min(op, cl) - 0.1,
        "close": cl,
        "kc_middle": mid,
        "kc_upper": mid + 1.0,
        "kc_lower": mid - 1.0,
        "atr": 1.0,
        "is_closed": is_closed,
    }


def _dual_exit_frames(side: str):
    base = 1_800_000_000_000
    expected = "UP" if side == "SHORT" else "DOWN"
    mids_1m = [100.0, 100.1, 100.2] if expected == "UP" else [100.2, 100.1, 100.0]
    mids_3m = [100.0, 100.2] if expected == "UP" else [100.2, 100.0]
    frame_1m = _df([
        _bar(base + 120_000 + i * 60_000, 100.0, 100.0, mid)
        for i, mid in enumerate(mids_1m)
    ], 60_000)
    frame_3m = _df([
        _bar(base - 60_000 + i * 180_000, 100.0, 100.0, mid)
        for i, mid in enumerate(mids_3m)
    ], 180_000)
    final_5m_close = 102.0 if side == "SHORT" else 98.0
    closes_5m = [100.0] * 9 + [final_5m_close]
    frame_5m = _df([
        _bar(base - 9 * 300_000 + i * 300_000, close, close, 100.0)
        for i, close in enumerate(closes_5m)
    ], 300_000)
    frame_5m["ma5"] = 100.0
    frame_5m["ma15"] = 100.0
    frame_5m.loc[frame_5m.index[-1], "kc_middle"] = (
        99.0 if side == "LONG" else 101.0
    )
    frame_1m.attrs.update({
        "df_3m": frame_3m,
        "df_5m": frame_5m,
        "snapshot_ms": base + 300_000,
    })
    return base, frame_1m, frame_3m, frame_5m


def _lobster_exit_frame(side: str, ratio: float = 0.8) -> tuple[int, pd.DataFrame]:
    snapshot_ms = int(time.time() * 1000)
    current_minute = snapshot_ms // 60_000 * 60_000
    base = current_minute - 15 * 60_000
    body = 6.5 * ratio / (14.0 - ratio)
    rows = [
        {
            "timestamp": base + index * 60_000,
            "open": 100.0,
            "high": 100.25,
            "low": 99.75,
            "close": 100.0,
            "kc_middle": 100.0,
            "kc_upper": 101.0,
            "kc_lower": 99.0,
            "is_closed": True,
        }
        for index in range(14)
    ]
    opened = 100.0
    close = opened - body if side == "LONG" else opened + body
    middle = 99.9 if side == "LONG" else 100.1
    rows.append({
        "timestamp": base + 14 * 60_000,
        "open": opened,
        "high": max(opened, close),
        "low": min(opened, close),
        "close": close,
        "kc_middle": middle,
        "kc_upper": middle + 1.0,
        "kc_lower": middle - 1.0,
        "is_closed": True,
    })
    frame = _df(rows, 60_000)
    frame.attrs["snapshot_ms"] = snapshot_ms
    return base, frame


def _append_lobster_exit_bar(
    frame: pd.DataFrame, side: str, ratio: float, *, doji: bool = False,
) -> None:
    last = frame.iloc[-1]
    timestamp = int(last["timestamp"]) + 60_000
    middle = float(last["kc_middle"])
    opened = float(last["close"])
    body = 0.0 if doji else 6.5 * ratio / (14.0 - ratio)
    close = opened if doji else opened - body if side == "LONG" else opened + body
    frame.loc[len(frame)] = {
        "timestamp": timestamp,
        "open": opened,
        "high": max(opened, close),
        "low": min(opened, close),
        "close": close,
        "kc_middle": middle,
        "kc_upper": middle + 1.0,
        "kc_lower": middle - 1.0,
        "is_closed": True,
    }


def _lobster_exit_position(side: str, base: int) -> dict:
    return {
        "symbol": "LOBSTER/USDT",
        "side": side,
        "entry_price": 100.0,
        "qty": 1.0,
        "open_timestamp_ms": base - 60_000,
        "position_uid": f"{side}:{base}",
        "extra": {},
    }


def _lobster_entry_frames(
    side: str = "LONG",
    direction_3m: str = "UP",
    direction_1m: str = "UP",
    *,
    width_1m_pct: float = 0.02,
    width_5m_pct: float = 0.02,
    five_minute_step: float = 0.2,
    opposite_candle_color: bool = False,
    five_minute_pattern: str = "confirmed_reversal",
):
    snapshot_ms = int(time.time() * 1000)
    base = (snapshot_ms // 300_000) * 300_000 - 300_000
    last_1m_open = (snapshot_ms // 60_000) * 60_000 - 60_000
    last_3m_open = (snapshot_ms // 180_000) * 180_000 - 180_000

    def direction_delta(direction: str) -> float:
        return {"UP": 0.01, "DOWN": -0.01, "FLAT": 0.0}[direction]

    def make_kc_frame(interval_ms: int, last_open: int, direction: str, width_pct: float):
        delta = direction_delta(direction)
        rows = []
        for index in range(20):
            middle = 100.0 + (index - 19) * delta
            width = middle * width_pct
            lower = middle - width / 2
            upper = middle + width / 2
            close = middle - width * 0.25 if side == "LONG" else middle + width * 0.25
            if opposite_candle_color and index == 19:
                opening = close + 0.3 if side == "LONG" else close - 0.3
            else:
                opening = close - 0.3 if side == "LONG" else close + 0.3
            rows.append({
                "timestamp": last_open - (19 - index) * interval_ms,
                "open": opening,
                "high": max(opening, close) + 0.05,
                "low": min(opening, close) - 0.05,
                "close": close,
                "kc_middle": middle,
                "kc_upper": upper,
                "kc_lower": lower,
                "atr": 1.0,
                "ma15": close,
                "is_closed": True,
            })
        return _df(rows, interval_ms)

    frame_1m = make_kc_frame(60_000, last_1m_open, direction_1m, width_1m_pct)
    frame_3m = make_kc_frame(180_000, last_3m_open, direction_3m, 0.02)
    if five_minute_pattern == "continuation":
        closes_5m = [
            100.0 + index * five_minute_step * (1 if side == "LONG" else -1)
            for index in range(20)
        ]
    elif five_minute_pattern == "single_turn":
        if side == "LONG":
            closes_5m = (
                [100.0] * 16
                + [100.0, 100.0 - five_minute_step,
                   100.0 - 2 * five_minute_step,
                   100.0 + 2 * five_minute_step]
            )
        else:
            closes_5m = (
                [100.0] * 16
                + [100.0, 100.0 + five_minute_step,
                   100.0 + 2 * five_minute_step,
                   100.0 - 2 * five_minute_step]
            )
    elif five_minute_pattern == "second_not_progressing":
        if side == "LONG":
            closes_5m = (
                [100.0] * 16
                + [100.0, 100.0 - five_minute_step,
                   100.0 + 1.5 * five_minute_step,
                   100.0 + 1.45 * five_minute_step]
            )
        else:
            closes_5m = (
                [100.0] * 16
                + [100.0, 100.0 + five_minute_step,
                   100.0 - 1.5 * five_minute_step,
                   100.0 - 1.45 * five_minute_step]
            )
    elif side == "LONG":
        closes_5m = (
            [100.0] * 16
            + [100.0, 100.0 - five_minute_step,
               100.0, 100.0 + five_minute_step]
        )
    else:
        closes_5m = (
            [100.0] * 16
            + [100.0, 100.0 + five_minute_step,
               100.0, 100.0 - five_minute_step]
        )
    rows_5m = []
    for index, close in enumerate(closes_5m):
        middle = 100.0
        width = middle * width_5m_pct
        rows_5m.append({
            "timestamp": base - (19 - index) * 300_000,
            "open": close - 0.1 if side == "LONG" else close + 0.1,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "kc_middle": middle,
            "kc_upper": middle + width / 2,
            "kc_lower": middle - width / 2,
            "atr": 1.0,
            "is_closed": True,
        })
    frame_5m = _df(rows_5m, 300_000)
    frame_1m.attrs.update({
        "df_3m": frame_3m,
        "df_5m": frame_5m,
        "snapshot_ms": snapshot_ms,
    })
    quote = float(frame_1m.iloc[-1]["close"])
    return base, frame_1m, frame_3m, frame_5m, quote, snapshot_ms


@pytest.mark.parametrize("side,direction_3m,direction_1m,expected", [
    ("LONG", "UP", "UP", "LONG"),
    ("LONG", "UP", "FLAT", None),
    ("LONG", "DOWN", "UP", None),
    ("SHORT", "DOWN", "DOWN", "SHORT"),
    ("SHORT", "DOWN", "FLAT", None),
    ("SHORT", "UP", "DOWN", None),
])
def test_5m_ema7_and_3m_1m_closed_midline_entry_state(
    side, direction_3m, direction_1m, expected, monkeypatch,
):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction_3m, direction_1m,
    )
    res_side, reason, evidence = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert res_side == expected
    if expected is not None:
        assert reason == f"LOBSTER_TRACK_5M_EMA7_{expected}"
        assert evidence["dir_3m"] == evidence["dir_1m"]


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_5m_entry_does_not_require_same_color_1m_candle(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    direction = "UP" if side == "LONG" else "DOWN"
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction, direction, opposite_candle_color=True,
    )
    evaluated_side, _, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert evaluated_side == side


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_5m_entry_requires_a_confirmed_two_bar_reversal(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    direction = "UP" if side == "LONG" else "DOWN"
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction, direction,
    )
    confirmed_side, _, confirmed = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert confirmed_side == side
    assert confirmed["reversal_confirmed"] is True
    assert confirmed["reversal_confirmation_bars"] == 2
    assert confirmed["turn_bar_id_5m"] < confirmed["bar_id_5m"]

    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction, direction, five_minute_pattern="continuation",
    )
    continuation_side, reason, evidence = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert continuation_side is None
    assert reason == "WAIT_5M_EMA7_REVERSAL_CONFIRMATION"
    assert evidence["reversal_confirmed"] is False

    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction, direction, five_minute_pattern="single_turn",
    )
    one_bar_side, reason, evidence = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert one_bar_side is None
    assert reason == "WAIT_5M_EMA7_REVERSAL_CONFIRMATION"
    assert evidence["reversal_confirmed"] is False

    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        side, direction, direction, five_minute_pattern="second_not_progressing",
    )
    stagnant_side, reason, evidence = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert stagnant_side is None
    assert reason == "WAIT_5M_EMA7_REVERSAL_CONFIRMATION"
    assert evidence["reversal_confirmed"] is False


@pytest.mark.parametrize("timeframe", ["1m", "5m"])
def test_5m_entry_blocks_narrow_keltner_channel(timeframe, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    width_1m = 0.001 if timeframe == "1m" else 0.02
    width_5m = 0.001 if timeframe == "5m" else 0.02
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        width_1m_pct=width_1m, width_5m_pct=width_5m,
    )

    side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )

    assert side is None
    assert reason == "BLOCKED_NARROW_KC_RANGE"


def test_5m_entry_requires_minimum_ema7_slope(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames(
        five_minute_step=0.005,
    )

    side, reason, evidence = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )

    assert side is None
    assert reason == "WAIT_5M_EMA7_TREND_OR_SLOPE"
    assert evidence["ema7_slope_pct"] < core.config.MIN_EMA7_SLOPE_PCT


def test_5m_entry_blocks_overextension_and_duplicate_filled_5m_bar(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames()
    upper = float(frame_1m.iloc[-1]["kc_upper"])
    side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, upper + 1.6,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert side is None
    assert reason == "BLOCKED_OVEREXTENDED_FROM_1M_MID"

    side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        last_entry_5m_bar_ms=base + 300_000,
        symbol="龙虾/USDT",
    )
    assert side is None
    assert reason == "BLOCKED_LOBSTER_5M_ENTRY_ALREADY_FILLED"


def test_5m_entry_requires_fresh_closed_data_and_20_bar_warmup(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames()
    frame_1m = frame_1m.iloc[-19:].copy()
    frame_1m.attrs.update({
        "timeframe_ms": 60_000,
        "is_closed_only": True,
        "trusted_closed": True,
        "df_3m": frame_3m,
        "df_5m": frame_5m,
        "snapshot_ms": snapshot_ms,
    })
    side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert side is None
    assert reason == "WARMING_UP_DATA"

    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames()
    side, reason, _ = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m,
        quote_timestamp=int(frame_1m.iloc[-1]["timestamp"]) + 59_999,
        symbol="龙虾/USDT",
    )
    assert side is None
    assert reason == "BLOCKED_LOBSTER_ENTRY_DATA_STALE"


def test_execution_math_gate_uses_lobster_authority_not_legacy_ma_rules(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry
    from core.services.math_execution_gate import validate_entry_at_execution

    monkeypatch.setattr(core.config, "PORT", 8006)
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames()
    side, _, signal = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    signal["valid"] = True
    context = {
        "entry_authority": "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE",
        "source": "PAPER_ACCOUNT",
        "entry_gate_quote": quote,
        "quote_timestamp": snapshot_ms / 1000,
        "raw_df": frame_1m,
        "frame_3m": frame_3m,
        "frame_5m": frame_5m,
        "lobster_5m_state_entry": signal,
    }

    allowed, reason = asyncio.run(validate_entry_at_execution(
        SimpleNamespace(), "龙虾/USDT", side, context,
        execution_price=quote,
    ))

    assert allowed
    assert reason == "LOBSTER_5M_STATE_AUTHORITY_APPROVED"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_lobster_exit_long_reverse_bar_closes_and_persists_retry(side):
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, evaluate_lobster_kc_exit,
    )

    base, frame = _lobster_exit_frame(side, ratio=1.3)
    position = _lobster_exit_position(side, base)
    evidence = evaluate_lobster_kc_exit(frame, side, position)
    assert evidence["reason"] == EXIT_REASONS["LONG_BODY"]
    assert evidence["body_atr"] >= 1.2
    assert position["extra"]["lobster_1m_kc_exit_state_v1"]["pending_reason"] == evidence["reason"]
    assert evaluate_lobster_kc_exit(frame, side, position)["reason"] == evidence["reason"]


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_lobster_exit_medium_requires_two_new_closed_bars(side):
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, evaluate_lobster_kc_exit,
    )

    base, frame = _lobster_exit_frame(side, ratio=0.8)
    position = _lobster_exit_position(side, base)
    assert evaluate_lobster_kc_exit(frame, side, position) is None
    state = position["extra"]["lobster_1m_kc_exit_state_v1"]
    assert state["count"] == 1
    assert evaluate_lobster_kc_exit(frame, side, position) is None
    assert state["count"] == 1
    _append_lobster_exit_bar(frame, side, ratio=0.8)
    evidence = evaluate_lobster_kc_exit(frame, side, position)
    assert evidence["reason"] == EXIT_REASONS["MEDIUM_2BAR"]


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_lobster_exit_small_and_doji_require_three_bars(side):
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, evaluate_lobster_kc_exit,
    )

    base, frame = _lobster_exit_frame(side, ratio=0.4)
    position = _lobster_exit_position(side, base)
    assert evaluate_lobster_kc_exit(frame, side, position) is None
    _append_lobster_exit_bar(frame, side, ratio=0.4, doji=True)
    assert evaluate_lobster_kc_exit(frame, side, position) is None
    _append_lobster_exit_bar(frame, side, ratio=0.4)
    evidence = evaluate_lobster_kc_exit(frame, side, position)
    assert evidence["reason"] == EXIT_REASONS["SMALL_3BAR"]


def test_lobster_exit_safe_close_clears_observation():
    from core.services.lobster_kc_exit_monitor import evaluate_lobster_kc_exit

    base, frame = _lobster_exit_frame("LONG", ratio=0.8)
    position = _lobster_exit_position("LONG", base)
    assert evaluate_lobster_kc_exit(frame, "LONG", position) is None
    _append_lobster_exit_bar(frame, "LONG", ratio=0.4)
    frame.loc[len(frame) - 1, "close"] = 100.1
    frame.loc[len(frame) - 1, "high"] = 100.1
    assert evaluate_lobster_kc_exit(frame, "LONG", position) is None
    state = position["extra"]["lobster_1m_kc_exit_state_v1"]
    assert state["active"] is False
    assert state["count"] == 0


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_lobster_exit_three_minute_midline_is_observation_floor(side):
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, evaluate_lobster_kc_exit,
    )

    base, frame = _lobster_exit_frame(side, ratio=0.8)
    position = _lobster_exit_position(side, base)
    adverse_close = 99.0 if side == "LONG" else 101.0
    frame_3m = _df([
        _bar(base + 9 * 60_000, 100.0, 100.0, 100.0),
        _bar(base + 12 * 60_000, adverse_close, adverse_close, 100.0),
    ], 180_000)
    evidence = evaluate_lobster_kc_exit(
        frame, side, position, frame_3m=frame_3m,
    )
    assert evidence["reason"] == EXIT_REASONS["3M_MIDLINE"]


def test_lobster_exit_state_resets_on_close_and_new_entry(monkeypatch):
    import core.config
    from core.models.trading_types import PositionStateMachine
    from core.services.lobster_kc_exit_monitor import LOBSTER_EXIT_STATE_KEY

    monkeypatch.setattr(core.config, "PORT", 8006)
    state_machine = PositionStateMachine("LOBSTER/USDT")
    position = state_machine.on_entry(
        Side.LONG, 100.0, 1.0,
        timestamp_ms=1_800_000_000_000,
        extra={LOBSTER_EXIT_STATE_KEY: {"active": True, "count": 2}},
    )
    assert LOBSTER_EXIT_STATE_KEY not in position.extra
    position.extra[LOBSTER_EXIT_STATE_KEY] = {"active": True, "count": 2}
    state_machine.on_close_completed(0.0, reason="MANUAL_CLOSE")
    assert state_machine.current_position is None
    assert LOBSTER_EXIT_STATE_KEY not in position.extra


def test_lobster_exit_status_reports_observation_and_fast_close():
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, exit_monitor_status,
    )

    status = exit_monitor_status(
        {"active": True, "kind": "SMALL", "count": 1, "last_body_atr": 0.3},
        has_position=True,
    )
    assert status["label"] == "1M小K觀察中 (1/3)：未破 3M中軌，等待轉回"
    pending = exit_monitor_status(
        {
            "pending_reason": EXIT_REASONS["LONG_BODY"],
            "last_body_atr": 1.4,
        },
        has_position=True,
    )
    assert pending["label"] == "觸發平倉：長K快平 (1.4x ATR) 立即平倉"


def test_outer_kc_turn_cannot_override_htf_exit_policy(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import (
        lobster_close_authority_problem,
        lobster_midline_exit_reason,
    )
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(core.config, "ONLY_CLOSE_ON_PROFIT_MIN_NET_USDT", 0.1)
    monkeypatch.setattr(core.config, "CLOSE_ON_PROFIT_MIN_PNL_TO_FEE_RATIO", 3.0)
    monkeypatch.setattr(core.config, "TAKER_FEE_RATE", 0.0005)
    monkeypatch.setattr(core.config, "SLIPPAGE_PCT", 0.0001)
    base = 1_800_000_000_000
    frame = _df([
        {
            "timestamp": base, "open": 100.0, "high": 102.0,
            "low": 100.0, "close": 101.8,
            "kc_upper": 101.5, "kc_middle": 100.0, "kc_lower": 98.5,
        },
        {
            "timestamp": base + 60_000, "open": 101.8, "high": 101.9,
            "low": 101.2, "close": 101.4,
            "kc_upper": 101.5, "kc_middle": 100.1, "kc_lower": 98.6,
        },
    ], 60_000)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5.0,
        "open_timestamp_ms": base - 300_000,
        "extra": {},
    }

    reason, ratio, _ = evaluate_lobster_three_layer_exit(
        frame, position, 101.4,
    )
    assert reason is None
    assert ratio == 0.0
    assert not lobster_midline_exit_reason("LOBSTER/USDT", "KC_OUTER_PEAK_TURN")
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", "KC_OUTER_PEAK_TURN", frame,
        position=position, current_price=101.4,
    ) == "BLOCKED_LOBSTER_CLOSE_REQUIRES_CLOSED_HTF_STRUCTURE"
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "SHORT", "KC_OUTER_PEAK_TURN", frame,
        position=position, current_price=101.4,
    ) == "BLOCKED_LOBSTER_CLOSE_REQUIRES_CLOSED_HTF_STRUCTURE"
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", "KC_OUTER_PEAK_TURN", frame,
        position=position, current_price=100.01,
    ) == "BLOCKED_LOBSTER_CLOSE_REQUIRES_CLOSED_HTF_STRUCTURE"


@pytest.mark.parametrize(
    "enabled,expected_reason",
    [
        (False, "BLOCKED_LOBSTER_PROFIT_LOCK_DISABLED"),
        (True, "BLOCKED_LOBSTER_LEGACY_PROFIT_LOCK"),
    ],
)
def test_only_v2_profit_lock_can_authorize_lobster_lock_exit(
    enabled, expected_reason, monkeypatch,
):
    import core.config
    from core.services.lobster_5m_policy import (
        lobster_close_authority_problem,
        lobster_midline_exit_reason,
    )

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(core.config, "ENABLE_PROFIT_LOCK", enabled)
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", "LADDER_LOCK_TIER_1", None,
        position={"entry_price": 100.0, "qty": 1.0, "extra": {}},
        current_price=101.0,
    ) == expected_reason
    assert not lobster_midline_exit_reason("LOBSTER/USDT", "LADDER_LOCK_TIER_1")
    assert lobster_midline_exit_reason(
        "LOBSTER/USDT", "EXIT_BY_NET_ROE_PROFIT_LOCK",
    ) is enabled


def test_lobster_post_exit_requires_fresh_1m_signal_and_qwen_prompt_json(monkeypatch):
    import core.config
    from core.ai_advisor import LocalAIAdvisor, get_qwen_trading_engine_prompt
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate, post_exit_reentry_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    prompt = get_qwen_trading_engine_prompt()
    assert "3M中軌向上" in prompt and "1M中軌向上" in prompt
    assert "3M中軌向下" in prompt and "1M中軌向下" in prompt
    assert "WAIT" in prompt

    assert post_exit_reentry_problem(SimpleNamespace(positions={}, trades=[]), "LOBSTER/USDT", "LONG", None, 100.0) is None
    closed_trade = {
        "action": "CLOSE_ALL",
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "reason": "EXIT_BY_LOBSTER_5M_EMA7_1M_KC_MIDLINE_REVERSAL",
        "timestamp_ms": 1_800_000_030_000,
    }
    account = SimpleNamespace(
        positions={},
        trades=[closed_trade],
        last_closed_trades={"LOBSTER/USDT": closed_trade},
        last_closed_at={"LOBSTER/USDT": closed_trade["timestamp_ms"]},
    )
    base = 1_800_000_000_000
    stale_frame = _df([_bar(base - 60_000, 100.0, 100.1, 100.0)], 60_000)
    stale_frame.attrs["snapshot_ms"] = base + 30_000
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", "SHORT", stale_frame, 100.0,
    ) == "BLOCKED_LOBSTER_POST_EXIT_COOLDOWN"
    sm = SimpleNamespace(
        last_closed_side=Side.LONG,
        last_closed_timestamp_ms=base + 30_000,
    )
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", symbol="LOBSTER/USDT",
        current_1m_bar_ms=base, signal_bar_ms=base - 60_000,
        frame_1m=stale_frame,
    )
    assert not ok and reason == "BLOCKED_LOBSTER_POST_EXIT_COOLDOWN"
    fresh_frame = _df([_bar(base + 60_000, 100.0, 100.1, 100.0)], 60_000)
    fresh_frame.attrs["snapshot_ms"] = base + 120_000
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", "SHORT", fresh_frame, 100.0,
    ) is None
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", symbol="LOBSTER/USDT",
        current_1m_bar_ms=base + 60_000, signal_bar_ms=base + 60_000,
        frame_1m=fresh_frame,
    )
    assert ok and reason == "PERMIT_LOBSTER_POST_EXIT_1M_COOLDOWN"

    captured = {}

    def fake_request(payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": json.dumps({"action": "WAIT", "reason": "模型等待"})}}]}

    advisor = LocalAIAdvisor(
        url="http://localhost:1234",
        enabled=True,
        request_fn=fake_request,
    )
    _, frame, frame_3m, frame_5m, quote, _ = _lobster_entry_frames()
    res = asyncio.run(advisor.evaluate_trading_decision(
        symbol="龙虾/USDT", timeframe="1m", macro_trend="NEUTRAL",
        position_status="NONE", entry_price=0.0, current_price=quote,
        holding_hours=0.0, highest_profit_margin=0.0, current_ma3=100.0,
        current_ma15=100.0, ma3_slope=0.0, frame_1m=frame, frame_3m=frame_3m,
    ))
    assert res["action"] == "OPEN_LONG"
    user_payload = json.loads(captured["messages"][1]["content"])
    assert user_payload["closed_1m_candles"][-1]["close"] == frame.iloc[-1]["close"]
    assert user_payload["closed_3m_candles"][-1]["kc_middle"] == frame_3m.iloc[-1]["kc_middle"]
    assert "ma5_slope" not in user_payload
    assert "ma15_slope" not in user_payload
    assert user_payload["deterministic_decision"]["action"] == "OPEN_LONG"


def test_lobster_close_math_gate_accepts_persisted_1m_exit_evidence(monkeypatch):
    import core.config
    from core.services.math_execution_gate import validate_exit_at_execution
    from core.services.lobster_kc_exit_monitor import (
        EXIT_REASONS, evaluate_lobster_kc_exit,
    )

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame = _lobster_exit_frame("SHORT", ratio=1.3)
    position = _lobster_exit_position("SHORT", base)
    evidence = evaluate_lobster_kc_exit(frame, "SHORT", position)
    assert evidence["reason"] == EXIT_REASONS["LONG_BODY"]
    account = SimpleNamespace(
        positions={"LOBSTER/USDT": position},
        position_meta={},
        _channel_exit_frames={"LOBSTER/USDT": frame},
        _macro_trend_frame_3m={"LOBSTER/USDT": None},
        _macro_trend_frame_5m={"LOBSTER/USDT": None},
    )

    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 101.0,
        EXIT_REASONS["LONG_BODY"],
    )[0] is True
    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 100.0,
        "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
    )[0] is False
    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 100.0,
        "EXIT_INITIAL_ATR_HARD_STOP",
    )[0] is False


def test_lobster_account_firewall_revalidates_5m_3m_1m_authority(monkeypatch):
    import core.config
    from core.services.entry_firewall import validate_account_entry
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    _, frame_1m, frame_3m, frame_5m, quote, snapshot_ms = _lobster_entry_frames()
    side, _, signal = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, quote,
        frame_5m=frame_5m, quote_timestamp=snapshot_ms,
        symbol="龙虾/USDT",
    )
    assert side == "LONG"
    signal["valid"] = True
    account = SimpleNamespace(
        positions={}, closing_lock=set(), pending_limit_orders={},
        system_emergency_halt=False, is_halted=False,
    )
    decision = asyncio.run(validate_account_entry(
        account,
        "龙虾/USDT",
        side,
        {
            "entry_authority": "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE",
            "source": "PAPER_ACCOUNT",
            "entry_gate_quote": quote,
            "quote_timestamp": snapshot_ms / 1000,
            "raw_df": frame_1m,
            "frame_3m": frame_3m,
            "frame_5m": frame_5m,
            "lobster_5m_state_entry": signal,
        },
    ))
    assert decision["type"] == "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE"
    assert decision["side"] == "LONG"
    stale_context = {
        "entry_authority": "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE",
        "source": "PAPER_ACCOUNT",
        "entry_gate_quote": quote,
        "quote_timestamp": time.time() - 10,
        "raw_df": frame_1m,
        "frame_3m": frame_3m,
        "frame_5m": frame_5m,
        "lobster_5m_state_entry": signal,
    }
    with pytest.raises(ValueError, match="LOBSTER_5M_FINAL_REVALIDATION_FAILED"):
        asyncio.run(validate_account_entry(
            account, "龙虾/USDT", side, stale_context,
        ))
    account.manual_review = True
    with pytest.raises(ValueError, match="LOBSTER_5M_ACCOUNT_HALTED"):
        asyncio.run(validate_account_entry(
            account, "龙虾/USDT", side, {
                **stale_context,
                "quote_timestamp": time.time(),
            },
        ))


def test_lobster_hard_stop_uses_atr_or_two_percent_fallback(monkeypatch):
    import core.config
    from core.services.exits import hard_stop_service

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(hard_stop_service, "POSITION_HARD_STOPS_ENABLED", False)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "atr": 1.5,
    }
    assert hard_stop_service.hard_stop_reason(position, 98.01) is None
    assert hard_stop_service.hard_stop_reason(position, 98.0) == "CIRCUIT_BREAKER_HARD_SL"
    position["entry_atr"] = 0.4
    assert hard_stop_service.hard_stop_reason(position, 98.81) is None
    assert hard_stop_service.hard_stop_reason(position, 98.8) == "CIRCUIT_BREAKER_HARD_SL"


@pytest.mark.parametrize(
    "side,entry_atr,before_stop,at_stop",
    [
        ("LONG", 0.4, 98.81, 98.8),
        ("SHORT", 0.4, 101.19, 101.2),
        ("LONG", 1.5, 98.01, 98.0),
        ("SHORT", 1.5, 101.99, 102.0),
    ],
)
def test_lobster_hard_stop_is_symmetric_and_uses_the_tighter_limit(
    side, entry_atr, before_stop, at_stop, monkeypatch,
):
    import core.config
    from core.services.exits import hard_stop_service

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(hard_stop_service, "POSITION_HARD_STOPS_ENABLED", False)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": side,
        "entry_price": 100.0,
        "entry_atr": entry_atr,
    }

    assert hard_stop_service.hard_stop_reason(position, before_stop) is None
    assert hard_stop_service.hard_stop_reason(position, at_stop) == "CIRCUIT_BREAKER_HARD_SL"


def test_dual_track_exit_strategy_uses_new_closed_1m_exit(monkeypatch):
    import core.config
    from core.services.exits.dual_track_exit_service import DualTrackExitStrategy
    from core.services.lobster_kc_exit_monitor import EXIT_REASONS

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame = _lobster_exit_frame("LONG", ratio=1.3)
    position = _lobster_exit_position("LONG", base)

    assert DualTrackExitStrategy().evaluate_exit(
        position, frame, current_price=99.0,
    ) == EXIT_REASONS["LONG_BODY"]


def test_lobster_account_does_not_track_percentage_profit_peaks(monkeypatch):
    import core.config
    from core.paper_account import PaperAccount
    from core.services.exits import staged_risk_service

    symbol = "LOBSTER/USDT"
    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "peak_roe": 0.02,
        "peak_pnl_pct": 0.02,
    }
    metadata = {"highest_pnl_pct": 0.02}
    account = SimpleNamespace(
        positions={symbol: position},
        position_meta={symbol: metadata},
        latest_prices={},
        _rapid_drop_window={},
        unrealized_pnl=0.0,
        _check_daily_reset=lambda: None,
        get_available_balance=lambda: 0.0,
        save_state=lambda: None,
    )

    async def no_staged_refresh(_account):
        return None

    monkeypatch.setattr(core.config, "DRY_RUN", False)
    monkeypatch.setattr(core.config, "TRADING_ENABLED", True)
    monkeypatch.setattr(
        staged_risk_service, "refresh_staged_runtimes", no_staged_refresh,
    )
    monkeypatch.setattr(staged_risk_service, "staged_enabled", lambda *_: False)
    monkeypatch.setattr(
        "core.services.lobster_5m_policy.lobster_5m_policy_enabled",
        lambda _symbol: True,
    )

    asyncio.run(PaperAccount.update_positions(account, {symbol: 102.0}))

    assert "highest_pnl_pct" not in metadata
    assert "peak_roe" not in position
    assert "peak_pnl_pct" not in position
