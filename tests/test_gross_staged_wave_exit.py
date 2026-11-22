import pytest

from core.services.exits.peak_trailing_exit import evaluate_peak_trailing
from core.services.exits.peak_trailing_exit import gross_lock_parameters, update_gross_lock_state


def _position(side):
    return {
        "side": side,
        "entry_mode": "CHANNEL_SWING",
        "open_timestamp": 60.0,
        "entry_price": 100.0,
        "qty": 2.0,
        "entry_atr": 1.0,
        "account_balance": 200.0,
    }


@pytest.mark.parametrize(
    "side,peak_price,pre_floor_price,floor_price",
    [
        ("LONG", 103.05, 101.46, 101.45),
        ("SHORT", 96.95, 98.54, 98.55),
    ],
)
def test_wave_watermark_holds_until_gross_staged_floor(
    side, peak_price, pre_floor_price, floor_price,
):
    position = _position(side)

    first = evaluate_peak_trailing(
        position, peak_price, 61_000, fee=0.0, slippage=0.0,
    )
    assert first is None
    assert position["peak_gross_pnl"] == pytest.approx(6.1)
    assert position["locked_gross_pnl"] == pytest.approx(2.9)
    assert position["profit_lock_step"] == 2
    assert "已鎖定 +1.45% / 2.90 USDT" in position["profit_lock_display_label"]

    assert evaluate_peak_trailing(
        position, pre_floor_price, 62_000, fee=0.0, slippage=0.0,
    ) is None

    exit_signal = evaluate_peak_trailing(
        position, floor_price, 63_000, fee=0.0, slippage=0.0,
    )
    assert exit_signal["type"] == "EXIT_BY_GROSS_STAGED_PROFIT_LOCK"
    assert exit_signal["locked_gross_pnl"] == pytest.approx(2.9)
    assert position["current_gross_pnl"] == pytest.approx(2.9)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_lock_does_not_arm_below_two_usdt_peak(side):
    position = _position(side)
    price = 102.3 if side == "LONG" else 97.7

    assert evaluate_peak_trailing(
        position, price, 61_000, fee=0.0, slippage=0.0,
    ) is None
    assert position["peak_gross_pnl"] == pytest.approx(4.6)
    assert position["locked_gross_pnl"] == 0.0
    assert position["gross_profit_lock_state"]["armed"] is False


@pytest.mark.parametrize(
    "balance,fee,breath,step,start",
    [(100, 0.80, 1.60, 0.65, 2.40),
     (150, 1.20, 2.40, 0.98, 3.60),
     (200, 1.60, 3.20, 1.30, 4.80)],
)
def test_equity_scaled_ladder_parameters(balance, fee, breath, step, start):
    assert gross_lock_parameters(balance) == {
        "account_balance": float(balance), "fee_buffer": fee,
        "breath_space": breath, "step_size": step,
        "start_threshold": start, "fee_buffer_pct": 0.8,
        "breath_space_pct": 1.6, "step_size_pct": 0.65,
        "start_threshold_pct": 2.4,
    }


def test_200_equity_second_level_locks_2_90_usdt():
    position = _position("LONG")
    update_gross_lock_state(position, 103.05)
    state = position["gross_profit_lock_state"]
    assert state["level"] == 2
    assert state["locked_gross_pnl"] == pytest.approx(2.90)
    assert "已鎖定 +1.45% / 2.90 USDT" in position["profit_lock_display_label"]
    assert "第2階 | 步長 0.65% | 回踩 1.60%" in position["profit_lock_display_label"]
