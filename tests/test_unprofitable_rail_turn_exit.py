import time

import pandas as pd
import pytest

from core.gates.ultimate_short_exit_gatekeeper import UltimateShortExitGatekeeper
from core.services.ma3_kc_rail_turn import healthy_single_counter_candle


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_confirmed_ma3_kc_rail_turn_closes_even_when_position_is_unprofitable(side):
    now = time.time()
    now_minute = int(now // 60)
    rows = []
    for index in range(12):
        stamp_minute = now_minute - 12 + index
        row = {
            "timestamp": stamp_minute * 60_000,
            "open": 100.0,
            "high": 108.0,
            "low": 92.0,
            "close": 99.0,
            "atr": 1.0,
            "ma3": 100.5,
            "ma5": 100.4,
            "ma15": 100.0,
            "kc_upper": 106.0,
            "kc_middle": 100.0,
            "kc_lower": 94.0,
            "is_closed": True,
        }
        rows.append(row)

    # Last two completed bars make KC_upper turn down + MA3 turn down + red body.
    rows[-3]["kc_upper"] = 106.0
    rows[-2]["kc_upper"] = 107.0
    rows[-1].update(kc_upper=106.5, open=100.0, close=99.0,
                    ma3=99.5, ma5=99.5, high=108.0)
    if side == "SHORT":
        # Mirror to KC_lower turning up + MA3 turning up + green body.
        for row in rows:
            row["open"], row["close"] = 100.0, 101.0
            row["ma3"] = 99.5
            row["kc_lower"] = 94.0
        rows[-3]["kc_lower"] = 94.0
        rows[-2]["kc_lower"] = 93.0
        rows[-1].update(kc_lower=93.5, open=100.0, close=101.0,
                        ma3=100.5, ma5=100.5, low=92.0)

    frame = pd.DataFrame(rows)
    frame.attrs.update(timeframe_ms=60_000, snapshot_ms=now * 1000)
    entry_price = 100.0
    quote = 99.0 if side == "LONG" else 101.0
    position = {
        "side": side,
        "entry_price": entry_price,
        "qty": 1.0,
        "open_timestamp": now - 10 * 60,
        "highest_price": 108.0,
        "lowest_price": 92.0,
    }

    result = UltimateShortExitGatekeeper.evaluate(
        "龙虾/USDT", position, {}, "EXIT_BY_MA3_KC_RAIL_TURN", quote,
        frame=frame, is_bar_closed=True, now=now,
    )

    assert result.verdict == "ALLOW"
    assert result.code == "EXIT_BY_MA3_KC_RAIL_TURN"
    assert quote < entry_price if side == "LONG" else quote > entry_price


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_single_counter_candle_inside_trend_ma5_is_held(side):
    now = time.time()
    rows = []
    for index in range(12):
        stamp_minute = int(now // 60) - 12 + index
        rows.append({
            "timestamp": stamp_minute * 60_000,
            "open": 100.0, "high": 108.0, "low": 92.0, "close": 100.5,
            "atr": 1.0, "ma3": 100.5, "ma5": 100.0, "ma15": 99.0,
            "kc_upper": 106.0, "kc_middle": 100.0, "kc_lower": 94.0,
            "is_closed": True,
        })
    rows[-3]["kc_upper"], rows[-2]["kc_upper"], rows[-1]["kc_upper"] = 106.0, 107.0, 106.5
    rows[-2]["high"] = 108.0
    if side == "LONG":
        rows[-2].update(open=100.0, close=101.0, ma5=100.0, ma15=99.0)
        rows[-1].update(open=102.0, close=101.5, ma5=101.0, ma15=100.0,
                        ma3=99.5, high=108.0)
        quote = 101.5
    else:
        for row in rows:
            row["kc_lower"] = 94.0
        rows[-3]["kc_lower"], rows[-2]["kc_lower"], rows[-1]["kc_lower"] = 94.0, 93.0, 93.5
        rows[-2].update(open=101.0, close=100.0, ma5=100.0, ma15=101.0)
        rows[-1].update(open=98.0, close=98.5, ma5=99.0, ma15=100.0,
                        ma3=100.5, low=92.0)
        quote = 98.5

    frame = pd.DataFrame(rows)
    frame.attrs.update(timeframe_ms=60_000, snapshot_ms=now * 1000)
    position = {
        "side": side, "entry_price": 100.0, "qty": 1.0,
        "open_timestamp": now - 10 * 60,
        "highest_price": 108.0, "lowest_price": 92.0,
    }

    assert healthy_single_counter_candle(frame, side)
    result = UltimateShortExitGatekeeper.evaluate(
        "龙虾/USDT", position, {}, "EXIT_BY_MA3_KC_RAIL_TURN", quote,
        frame=frame, is_bar_closed=True, now=now,
    )
    assert result.verdict != "ALLOW"
