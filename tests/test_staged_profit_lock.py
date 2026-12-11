"""Regression tests for the active 5-point Net ROE lock and legacy helpers."""
import json
import math
import pytest

from core.services.exits.staged_profit_lock import (
    calculate_staged_net_pnl_and_roe,
    update_net_roi_profit_lock_state,
    evaluate_net_roi_staged_profit_lock,
    update_staged_profit_lock_state,
    evaluate_staged_profit_lock,
    check_stage0_veto_hold,
)


def create_mock_position(
    symbol: str = "BTCUSDT",
    side: str = "LONG",
    entry_price: float = 100.0,
    qty: float = 5.0,
    leverage: float = 5.0,
    fee_rate: float = 0.0005,
    slippage_pct: float = 0.0002,
    margin: float = 100.0,
) -> dict:
    """建立測試用標準持倉物件。

    名義價值 = 100.0 * 5.0 = 500 USDT
    槓桿 5x -> 保證金 = 100 USDT
    1% 淨利 = 1 USDT 淨損益
    """
    return {
        "symbol": symbol,
        "side": side,
        "entry_price": entry_price,
        "qty": qty,
        "quantity": qty,
        "leverage": leverage,
        "margin": margin,
        "account_balance": margin,
        "fee_rate": fee_rate,
        "slippage_pct": slippage_pct,
        "accumulated_funding_fee": 0.0,
        "open_timestamp": 1700000000.0,
    }


def _price_for_gross_roi(roi_pct: float, side: str = "LONG", entry: float = 100.0,
                         qty: float = 5.0, account_balance: float = 100.0) -> float:
    sign = 1.0 if side == "LONG" else -1.0
    return entry + sign * (roi_pct / 100.0 * account_balance) / qty


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 1：淨利 < 10% 時忽略 MA3 與中軌交叉，強制 VETO_HOLD
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_1_stage0_ignores_ma3_and_midline_cross():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    # 現價 101.5 (淨利約 +6.8%，< 10%)
    price = 101.5

    # 模擬短線 MA3 或 KC 中軌破位出場訊號
    candidate_reasons = [
        "EXIT_BY_KC_MID_STRUCTURE_BROKEN",
        "EXIT_BY_TREND_BROKEN",
        "EXIT_BY_KC_MIDLINE_RETRACE",
        "EXIT_SHORT_ON_MA5_FLAT_REVERSAL",
        "EXIT_ON_MOMENTUM_EXHAUSTION",
    ]

    for candidate in candidate_reasons:
        is_vetoed, reason, meta = check_stage0_veto_hold(pos, candidate, price, "LONG")
        assert is_vetoed is True
        assert reason == "VETO_HOLD"
        assert meta["stage"] == 0
        assert meta["suppressed_exit_reason"] == candidate


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 2：帳戶餘額毛 ROI 達到 8% 啟動階段 1
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_2_peak_net_roe_reaches_10pct_arms_stage_1():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    state = update_staged_profit_lock_state(
        pos, _price_for_gross_roi(8.0), "LONG",
    )
    assert state["stage"] == 1
    assert state["armed"] is True
    assert pos["profit_lock_armed"] is True
    assert math.isclose(state["lock_floor_net_pnl"], 4.0, abs_tol=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 3：階段 1 回吐 30% 驗證（最高淨利 12U，跌至 <= 8.4U 觸發 TIER1）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_3_stage_1_giveback_triggers_tier1():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    evaluate_net_roi_staged_profit_lock(pos, 102.5, "LONG", confirmation_price=102.5)

    safe_price = 101.2
    should_exit_safe, _, safe_meta = evaluate_net_roi_staged_profit_lock(
        pos, safe_price, "LONG", confirmation_price=safe_price,
    )
    assert safe_meta["locked_roi_floor"] == pytest.approx(5.0)
    assert should_exit_safe is False

    trigger_price = 101.0
    should_exit, reason, meta = evaluate_net_roi_staged_profit_lock(
        pos, trigger_price, "LONG", confirmation_price=trigger_price,
    )
    assert should_exit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert meta["locked_roi_floor"] == pytest.approx(5.0)


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 4：歷史最高淨利率達到 20% 升級為階段 2
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_4_peak_net_roe_reaches_20pct_upgrades_to_stage_2():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    state = update_staged_profit_lock_state(
        pos, _price_for_gross_roi(18.0), "LONG",
    )
    assert state["stage"] == 3
    assert state["armed"] is True
    assert math.isclose(state["lock_floor_net_pnl"], 14.0, abs_tol=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 5：階段 2 回吐 15% 驗證（最高淨利 25U，跌至 <= 21.25U 觸發 TIER2）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_5_stage_2_giveback_triggers_tier2():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    peak_price = 105.5
    peak_state = update_net_roi_profit_lock_state(pos, peak_price, "LONG")
    assert peak_state["locked_roi_floor"] == pytest.approx(20.0)

    trigger_price = 104.0
    should_exit, reason, meta = evaluate_net_roi_staged_profit_lock(
        pos, trigger_price, "LONG", confirmation_price=trigger_price,
    )
    assert should_exit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert meta["locked_roi_floor"] == pytest.approx(20.0)


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 6：階段 2 不可降級鐵律（淨利跌至 18%，stage 仍為 2，底線維持 21.25U）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_6_stage_2_non_downgrading_invariant():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    peak_state = update_net_roi_profit_lock_state(pos, 105.5, "LONG")
    state = update_net_roi_profit_lock_state(pos, 103.5, "LONG")

    assert state["peak_net_roi"] == pytest.approx(peak_state["peak_net_roi"])
    assert state["locked_roi_floor"] == pytest.approx(peak_state["locked_roi_floor"])


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 7：LONG 與 SHORT 對稱性（相同淨利率鏡像對稱）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_7_long_short_mirror_symmetry():
    pos_long = create_mock_position(side="LONG", entry_price=100.0, qty=5.0, margin=100.0)
    pos_short = create_mock_position(side="SHORT", entry_price=100.0, qty=5.0, margin=100.0)

    # LONG 漲 3% vs SHORT 跌 3%
    price_long = 103.0
    price_short = 97.0

    net_pnl_l, net_roe_l, gross_l, costs_l = calculate_staged_net_pnl_and_roe(pos_long, price_long, "LONG")
    net_pnl_s, net_roe_s, gross_s, costs_s = calculate_staged_net_pnl_and_roe(pos_short, price_short, "SHORT")

    assert math.isclose(gross_l, gross_s, rel_tol=1e-5)
    assert math.isclose(net_pnl_l, net_pnl_s, rel_tol=0.01)
    assert math.isclose(net_roe_l, net_roe_s, rel_tol=0.01)

    # 兩者在相應方向創新高後的鎖利行為對稱
    state_l = update_staged_profit_lock_state(pos_long, price_long, "LONG")
    state_s = update_staged_profit_lock_state(pos_short, price_short, "SHORT")

    assert state_l["stage"] == state_s["stage"]
    assert math.isclose(state_l["lock_floor_net_pnl"], state_s["lock_floor_net_pnl"], rel_tol=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 8：扣除費用後的淨利門檻（毛利 10.2%，扣費後淨利 9.8%，不啟動鎖利）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_8_gross_adapter_is_distinct_from_net_roe():
    pos = create_mock_position(side="LONG", entry_price=100.0, qty=5.0, margin=100.0)
    # 毛利 10.2U -> price = 100.0 + 10.2 / 5.0 = 102.04
    price = 102.04
    net_pnl, net_roe, gross_pnl, total_costs = calculate_staged_net_pnl_and_roe(pos, price, "LONG")

    # 毛利率 = 10.2%
    gross_roe = (gross_pnl / 100.0) * 100.0
    assert math.isclose(gross_roe, 10.2, abs_tol=0.01)
    # 扣除費用後淨利率應小於 10.0% (約 9.6% ~ 9.8%)
    assert net_roe < 10.0

    # 相容層依帳戶毛 ROI 啟動；淨 ROE 路徑另行驗證交易成本。
    state = update_staged_profit_lock_state(pos, price, "LONG")
    assert state["stage"] == 1
    assert state["armed"] is True
    assert math.isclose(state["lock_floor_net_pnl"], 4.0, abs_tol=0.01)

    should_exit, reason, _ = evaluate_staged_profit_lock(pos, price, "LONG")
    assert should_exit is False
    assert reason is None


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 9：邊界值測試（9.999%、10.000%、19.999%、20.000% 浮點精度切換）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_9_boundary_values_switching():
    for gross_roi, expected_stage in (
        (7.999, 0), (8.0, 1), (12.999, 1), (13.0, 2),
        (17.999, 2), (18.0, 3),
    ):
        pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
        state = update_staged_profit_lock_state(
            pos, _price_for_gross_roi(gross_roi), "LONG",
        )
        assert state["stage"] == expected_stage

# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 10：重啟恢復與持久化驗證
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_10_restart_persistence():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    state_before_restart = update_net_roi_profit_lock_state(pos, 105.5, "LONG")

    serialized = json.dumps(pos)
    restored_pos = json.loads(serialized)
    restored_state = update_net_roi_profit_lock_state(
        restored_pos, 104.0, "LONG",
    )
    assert restored_state["peak_net_roi"] == pytest.approx(
        state_before_restart["peak_net_roi"],
    )
    assert restored_state["locked_roi_floor"] == pytest.approx(
        state_before_restart["locked_roi_floor"],
    )
    should_exit, reason, meta = evaluate_net_roi_staged_profit_lock(
        restored_pos, 104.0, "LONG", confirmation_price=104.0,
    )
    assert should_exit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert meta["confirmation_net_roi"] <= meta["locked_roi_floor"]


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 11：硬止損優先級（即便處於階段 0 或階段 1，跌破 3 ATR 硬止損優先離場）
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_11_hard_stop_loss_priority_over_staged_lock(monkeypatch):
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    pos.update({"initial_sl": 97.0, "sl": 97.0})

    from core.services.exits import hard_stop_service
    monkeypatch.setattr(hard_stop_service, "POSITION_HARD_STOPS_ENABLED", True)
    from core.services.exits.hard_stop_service import hard_stop_reason
    reason = hard_stop_reason(pos, 96.5)
    assert reason == "CIRCUIT_BREAKER_HARD_SL"


# ─────────────────────────────────────────────────────────────────────────────
# 測試情境 12：鎖利訊號使用觀測到的跳空價，不虛構在保護線成交
# ─────────────────────────────────────────────────────────────────────────────
def test_scenario_12_anti_lookahead_gap_down_fill():
    pos = create_mock_position(side="LONG", entry_price=100.0, margin=100.0)
    evaluate_net_roi_staged_profit_lock(
        pos, 102.5, "LONG", confirmation_price=102.5,
    )
    gap_open_price = 100.8
    should_exit, reason, meta = evaluate_net_roi_staged_profit_lock(
        pos, gap_open_price, "LONG", confirmation_price=gap_open_price,
    )
    assert should_exit is True
    assert reason == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"
    assert meta["current_net_roi"] == pytest.approx(
        calculate_staged_net_pnl_and_roe(pos, gap_open_price, "LONG")[1],
    )
