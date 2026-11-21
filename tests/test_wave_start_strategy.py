import math
import time

import pandas as pd

from core.services.exits.priority_exit_manager import evaluate_priority_exit
from core.services.strategies.wave_start_entry import evaluate_wave_start_entry


class _Account:
    def __init__(self):
        self.positions = {}
        self.trades = []
        self.entry_filter_last = {
            "kc_midline_wave_entry": {
                "setups": {},
                "last_observed_closed_bar": {},
            },
        }

    def save_state(self):
        return None


def _entry_frame():
    rows = []
    start = 1_700_000_000_000
    for index in range(8):
        middle = 99.8 + index * 0.025
        ma5 = 97.0 + index * 0.1
        ma15 = 97.6 + index * 0.01
        opening = middle - 0.1
        close = middle - 0.02
        if index == 6:
            opening, close = 99.95, 99.95
            ma5, ma15 = 97.4, 97.6
        elif index == 5:
            ma5 = 97.2
        elif index == 7:
            opening, close = 99.9, 100.1
            ma5, ma15 = 97.7, 97.3
        rows.append({
            "timestamp": start + index * 60_000,
            "is_closed": True,
            "open": opening,
            "high": max(opening, close) + 0.1,
            "low": min(opening, close) - 0.1,
            "close": close,
            "atr": 2.0,
            "ma5": ma5,
            "ma15": ma15,
            "kc_lower": middle - 5.0,
            "kc_middle": middle,
            "kc_upper": middle + 5.0,
        })
    live = {
        "timestamp": start + 8 * 60_000,
        "is_closed": False,
        "open": 98.0,
        "high": 98.3,
        "low": 97.6,
        "close": 97.8,
        "atr": 2.0,
        "ma5": 97.7,
        "ma15": 97.3,
        "kc_lower": 95.0,
        "kc_middle": 100.0,
        "kc_upper": 105.0,
    }
    frame = pd.DataFrame(rows + [live])
    frame.attrs.update(
        timeframe_ms=60_000.0,
        snapshot_ms=start + 9 * 60_000,
    )
    return frame, start


def test_midline_cross_arms_setup_then_macro_zone_retest_can_enter():
    frame, start = _entry_frame()
    account = _Account()
    account.entry_filter_last["kc_midline_wave_entry"][
        "last_observed_closed_bar"
    ]["LOBSTER/USDT"] = start + 6 * 60_000

    blocked = evaluate_wave_start_entry(
        frame, 99.0, account=account, symbol="LOBSTER/USDT",
    )
    assert blocked is None
    setup = account.entry_filter_last["kc_midline_wave_entry"]["setups"][
        "LOBSTER/USDT"
    ]
    assert setup["side"] == "LONG"

    candidate = evaluate_wave_start_entry(
        frame, 98.3, account=account, symbol="LOBSTER/USDT",
    )
    assert candidate is not None
    assert candidate["side"] == "LONG"
    assert candidate["entry_phase"] == "KC_MIDLINE_RETEST"
    assert candidate["kc_position"] <= 0.35
    assert candidate["wave_start_strategy"] is True


def test_wave_setup_is_not_backfilled_after_state_initialization():
    frame, _ = _entry_frame()
    account = _Account()

    assert evaluate_wave_start_entry(
        frame, 98.3, account=account, symbol="LOBSTER/USDT",
    ) is None
    assert "LOBSTER/USDT" not in account.entry_filter_last[
        "kc_midline_wave_entry"
    ]["setups"]


def _closed_exit_frame(side):
    start = math.floor(1_700_000_000_000 / 60_000) * 60_000
    mids = [100.2, 100.0, 100.1] if side == "SHORT" else [99.8, 100.2, 100.1]
    rows = []
    for index, middle in enumerate(mids):
        opening = 100.0
        close = 100.0
        if index >= 1:
            if side == "SHORT":
                opening, close = 100.05, 100.2 + 0.2 * (index - 1)
            else:
                opening, close = 100.1 - 0.1 * (index - 1), 100.0 - 0.1 * (index - 1)
        rows.append({
            "timestamp": start + index * 60_000,
            "is_closed": True,
            "open": opening,
            "high": max(opening, close) + 0.1,
            "low": min(opening, close) - 0.1,
            "close": close,
            "atr": 1.0,
            "ma5": close,
            "ma15": 100.0,
            "kc_lower": middle - 2.0,
            "kc_middle": middle,
            "kc_upper": middle + 2.0,
        })
    frame = pd.DataFrame(rows)
    frame.attrs.update(timeframe_ms=60_000.0, snapshot_ms=start + 3 * 60_000)
    return frame, start


def test_two_closed_bars_and_kc_middle_turn_authorize_mirrored_exits():
    for side in ("LONG", "SHORT"):
        frame, start = _closed_exit_frame(side)
        position = {
            "symbol": "LOBSTER/USDT",
            "side": side,
            "entry_price": 100.0,
            "entry_atr": 1.0,
            "open_timestamp": start / 1000.0,
        }
        result = evaluate_priority_exit(
            position, frame, None, 100.0, {}, now=frame.attrs["snapshot_ms"] / 1000,
        )
        assert result["priority"] == 1
        assert result["reason"] == "PRIORITY_EXIT_P1_KC_MIDLINE_REVERSAL"


def test_single_reverse_body_at_two_atr_is_immediate_priority_zero():
    now = time.time()
    now_ms = now * 1000.0
    live_stamp = math.floor(now_ms / 60_000) * 60_000
    frame = pd.DataFrame([
        {
            "timestamp": live_stamp - 60_000,
            "is_closed": True,
            "open": 100.0,
            "high": 100.2,
            "low": 99.8,
            "close": 100.0,
            "atr": 2.0,
            "kc_middle": 100.0,
            "kc_upper": 104.0,
            "kc_lower": 96.0,
        },
        {
            "timestamp": live_stamp,
            "is_closed": False,
            "open": 100.0,
            "high": 104.1,
            "low": 99.9,
            "close": 104.1,
            "atr": 2.0,
            "kc_middle": 100.0,
            "kc_upper": 104.0,
            "kc_lower": 96.0,
        },
    ])
    frame.attrs.update(timeframe_ms=60_000.0, snapshot_ms=now_ms)
    result = evaluate_priority_exit(
        {
            "symbol": "1000PEPE/USDT",
            "side": "SHORT",
            "entry_price": 100.0,
            "entry_atr": 10.0,
            "open_timestamp": live_stamp / 1000.0 - 120.0,
        },
        frame,
        None,
        104.1,
        {},
        now=now,
    )

    assert result["priority"] == 0
    assert result["reason"] == "PRIORITY_EXIT_P0_EXTREME_ADVERSE_BODY"
    assert result["evidence"]["atr"] == 2.0
