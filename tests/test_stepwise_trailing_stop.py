import pytest
from core.services.exits.stepwise_trailing_stop import check_stepwise_trailing_stop
from core.services.exits.authorized_position_exit import UltimateExitGatekeeper


def test_stepwise_trailing_stop_long():
    # Long position: entry = 100, leverage = 5x
    pos = {
        "side": "LONG",
        "entry_price": 100.0,
        "leverage": 5.0,
        "peak_roi": 0.0,
    }

    # Price moves to 101.5 (+1.5% -> ROI = +7.5% < 8%)
    should_close, reason = check_stepwise_trailing_stop(pos, 101.5)
    assert not should_close
    assert pos["peak_roi"] == pytest.approx(7.5)

    # Price moves to 102.0 (+2.0% -> ROI = +10.0% >= 8%)
    should_close, reason = check_stepwise_trailing_stop(pos, 102.0)
    assert not should_close
    assert pos["peak_roi"] == pytest.approx(10.0)

    # Price drops to 101.7 (+1.7% -> ROI = +8.5%, drawdown = 1.5% < 3.0%)
    should_close, reason = check_stepwise_trailing_stop(pos, 101.7)
    assert not should_close

    # Price drops to 101.3 (+1.3% -> ROI = +6.5%, drawdown = 3.5% >= 3.0%)
    should_close, reason = check_stepwise_trailing_stop(pos, 101.3)
    assert should_close
    assert "觸發階梯移動鎖利平倉" in reason
    assert "最高浮盈 10.00%" in reason
    assert "回撤 3.50% >= 3.0%" in reason


def test_stepwise_trailing_stop_short():
    # Short position: entry = 100, leverage = 5x
    pos = {
        "side": "SHORT",
        "entry_price": 100.0,
        "leverage": 5.0,
        "peak_roi": 0.0,
    }

    # Price drops to 97.0 (+3.0% drop for short -> ROI = +15.0% >= 13% tier)
    should_close, reason = check_stepwise_trailing_stop(pos, 97.0)
    assert not should_close
    assert pos["peak_roi"] == pytest.approx(15.0)

    # Price rebounds to 97.5 (ROI = 2.5% * 5 = +12.5%, drawdown = 2.5% < 3.0%)
    should_close, reason = check_stepwise_trailing_stop(pos, 97.5)
    assert not should_close

    # Price rebounds to 97.8 (ROI = 2.2% * 5 = +11.0%, drawdown = 4.0% >= 3.0%)
    should_close, reason = check_stepwise_trailing_stop(pos, 97.8)
    assert should_close
    assert "觸發階梯移動鎖利平倉" in reason
    assert "最高浮盈 15.00%" in reason
    assert "回撤 4.00% >= 3.0%" in reason


def test_authorized_exit_allows_stepwise():
    pos = {"side": "SHORT", "entry_price": 100.0}
    reason = "ACTIVE_EXIT_STEPWISE_PROFIT_LOCK|觸發階梯移動鎖利平倉：最高浮盈 15.00%"
    allowed = UltimateExitGatekeeper.can_execute_exit("龙虾/USDT", pos, {}, reason, 97.8)
    assert allowed is True
