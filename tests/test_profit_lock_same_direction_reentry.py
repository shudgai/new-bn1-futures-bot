"""單元測試：鎖利平倉後同向快速重進場豁免與重進場條件門禁。"""
import time
import pytest
from unittest.mock import MagicMock

from core.models.trading_types import (
    PositionStateMachine as ModelPositionStateMachine,
    PositionStatus,
    Side,
)
from core.gates.unified_pipeline_gates import (
    PositionStateMachine as PipelinePositionStateMachine,
)
from core.services.reverse_entry_cooldown_lock import (
    check_same_direction_reentry_cooldown,
    is_profit_lock_reason,
)
from core.gates.master_gate_funnel import (
    MasterGateFunnel,
    MarketSnapshot,
)


def test_is_profit_lock_reason_detection():
    """驗證各類中英文鎖利關鍵字均能被正確識別。"""
    assert is_profit_lock_reason("PROFIT_LOCK") is True
    assert is_profit_lock_reason("EXIT_BY_RATCHET_PROFIT_LOCK") is True
    assert is_profit_lock_reason("EXIT_BY_TRAILING_PROFIT_LOCK") is True
    assert is_profit_lock_reason("STAGED_PROFIT_LOCK_TIER1") is True
    assert is_profit_lock_reason("觸發階梯鎖利/止損 (Ladder Lock/Stop-Loss)") is True
    assert is_profit_lock_reason("動態移動保底線") is True
    assert is_profit_lock_reason("固定階梯鎖利") is True
    assert is_profit_lock_reason("BREAKEVEN_LOCK") is True

    # 非鎖利關鍵字
    assert is_profit_lock_reason("STOP_LOSS") is False
    assert is_profit_lock_reason("HARD_STOP_LOSS") is False
    assert is_profit_lock_reason("CIRCUIT_BREAKER_HARD_SL") is False
    assert is_profit_lock_reason("MANUAL_CLOSE") is False
    assert is_profit_lock_reason("") is False
    assert is_profit_lock_reason(None) is False


def test_model_position_state_machine_profit_lock_cooldown_reduction():
    """閘門 ①: 驗證 PositionStateMachine (models) 鎖利平倉後同向冷卻降為 0 或 1 根且放行同向。"""
    sm = ModelPositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)

    # 1. 開多單
    sm.on_entry(Side.LONG, entry_price=10.0, qty=1.0)
    assert sm.status == PositionStatus.OPEN

    # 2. 鎖利平倉 (PROFIT_LOCK)
    sm.on_close_initiated()
    sm.on_close_completed(realized_pnl=2.5, reason="EXIT_BY_RATCHET_PROFIT_LOCK")

    # 鎖利平倉清除冷卻；同根限制由 Step 4 的 K 線時間戳獨立執行。
    assert sm.cooldown_remaining_bars == 0
    assert sm.status == PositionStatus.NONE
    assert sm.last_closed_reason == "EXIT_BY_RATCHET_PROFIT_LOCK"

    # 同向開多 (LONG) 必須豁免放行
    allowed_long, reason_long = sm.can_open(Side.LONG)
    assert allowed_long is True
    assert reason_long == "AUTHORIZED"

    restored = ModelPositionStateMachine.from_dict({
        "symbol": "龙虾/USDT",
        "cooldown_bars_config": 2,
        "status": PositionStatus.COOLDOWN.value,
        "cooldown_remaining_bars": 2,
        "last_closed_reason": "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK",
    })
    assert restored.cooldown_bars_config == 0
    assert restored.cooldown_remaining_bars == 0
    assert restored.status == PositionStatus.NONE

    # 3. 對照組：普通虧損平倉
    sm_loss = ModelPositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)
    sm_loss.on_entry(Side.LONG, entry_price=10.0, qty=1.0)
    sm_loss.on_close_initiated()
    sm_loss.on_close_completed(realized_pnl=-1.0, reason="STOP_LOSS_TRIGGERED")

    assert sm_loss.cooldown_remaining_bars == 2
    # 同向開多必須被擋
    allowed_loss_long, reason_loss_long = sm_loss.can_open(Side.LONG)
    assert allowed_loss_long is False
    assert any(marker in reason_loss_long for marker in ("COOLDOWN_ACTIVE", "COOLDOWN_LOCK"))


def test_pipeline_position_state_machine_profit_lock_exemption():
    """閘門 ①: 驗證 Pipeline PositionStateMachine 鎖利平倉豁免冷卻與 CHASING_VETO。"""
    sm = PipelinePositionStateMachine(cooldown_bars=3)

    # 記錄鎖利平倉 (在 bar_index=10 平多，最高價 12.0，平倉價 11.5)
    sm.record_exit(
        side="LONG",
        bar_index=10,
        exit_price=11.5,
        peak_price=12.0,
        reason="PROFIT_LOCK",
    )

    # 剛過 0 根 K 棒 (current_bar_index=10)，價格回踩至 11.2 (低於前高 12.0)
    allowed, reason = sm.validate_entry_cooldown(
        candidate_side="LONG",
        current_bar_index=10,
        current_price=11.2,
    )
    # 鎖利平倉必須豁免 K 棒冷卻，且豁免 CHASING_VETO (不要求突破前高 12.0)
    assert allowed is True
    assert "進場條件通過冷卻與追價審查" in reason

    # 對照組：一般平倉 (非鎖利)
    sm_normal = PipelinePositionStateMachine(cooldown_bars=3)
    sm_normal.record_exit(
        side="LONG",
        bar_index=10,
        exit_price=10.0,
        peak_price=12.0,
        reason="NORMAL_EXIT",
    )
    allowed_normal, reason_normal = sm_normal.validate_entry_cooldown(
        candidate_side="LONG",
        current_bar_index=10,
        current_price=11.2,
    )
    assert allowed_normal is False
    assert "COOLDOWN_VETO" in reason_normal


def test_same_direction_reentry_cooldown_profit_lock_zero_delay():
    """閘門 ②: 驗證 check_same_direction_reentry_cooldown 鎖利平倉後 120 秒同向冷卻歸零。"""
    # 鎖利平倉，僅過 10 秒
    trade_profit_lock = {
        "side": "long",
        "time": 1000.0,
        "reason": "EXIT_BY_RATCHET_PROFIT_LOCK",
    }
    allowed, reason = check_same_direction_reentry_cooldown(
        target_action="OPEN_LONG",
        last_closed_trade=trade_profit_lock,
        cooldown_seconds=120.0,
        now_ts=1010.0,
    )
    assert allowed is True
    assert reason is None

    # 中文「動態移動保底線」亦放行
    trade_cn_lock = {
        "side": "short",
        "time": 2000.0,
        "reason": "觸發動態移動保底線止盈",
    }
    allowed_cn, reason_cn = check_same_direction_reentry_cooldown(
        target_action="OPEN_SHORT",
        last_closed_trade=trade_cn_lock,
        cooldown_seconds=120.0,
        now_ts=2005.0,
    )
    assert allowed_cn is True
    assert reason_cn is None

    # 對照組：止損平倉，未滿 120 秒必須被阻擋
    trade_sl = {
        "side": "long",
        "time": 1000.0,
        "reason": "STOP_LOSS_HIT",
    }
    allowed_sl, reason_sl = check_same_direction_reentry_cooldown(
        target_action="OPEN_LONG",
        last_closed_trade=trade_sl,
        cooldown_seconds=120.0,
        now_ts=1010.0,
    )
    assert allowed_sl is False
    assert "SAME_DIRECTION_REENTRY_COOLDOWN" in reason_sl


def test_master_gate_funnel_profit_lock_reentry_long_and_short():
    """驗證 MasterGateFunnel.is_profit_lock_reentry 與重進場條件。"""
    # 1. 滿足條件的多單重進場
    # KC 中軌向上: 10.0 > 9.9
    # MA5 順向側: ma5=10.2 >= ma15=10.1
    # 價格回踩站穩 MA5 收陽: open=10.15, low=10.1, close=10.25, quote=10.25
    # 防貼軌: kc_upper=10.6, quote <= 10.6 - 0.15*0.2 = 10.57, atr=0.2
    m_long = MarketSnapshot(
        symbol="BTC/USDT",
        quote=10.25,
        open_price=10.15,
        high_price=10.30,
        low_price=10.10,
        close_price=10.25,
        ma3_curr=10.22,
        ma3_prev=10.18,
        ma5_curr=10.20,
        ma5_prev=10.15,
        ma15_curr=10.10,
        ma15_prev=10.05,
        kc_upper=10.60,
        kc_middle=10.00,
        kc_middle_prev=9.95,
        kc_lower=9.40,
        atr=0.2,
        macro_trend="BULLISH",
        ma_cross_count_8=0,
    )
    assert MasterGateFunnel.is_profit_lock_reentry(m_long, "LONG") is True
    priority_trigger_long = MasterGateFunnel.priority_channel(m_long, "LONG")
    assert priority_trigger_long == "TRIGGER_PROFIT_LOCK_REENTRY_LONG"

    # 2. 外軌距離不再阻擋已確認的多頭延續接回
    m_long_too_high = MarketSnapshot(
        symbol="BTC/USDT",
        quote=10.59,  # 超出 kc_upper - 0.15*atr (10.57)
        open_price=10.20,
        high_price=10.60,
        low_price=10.15,
        close_price=10.59,
        ma3_curr=10.55,
        ma3_prev=10.45,
        ma5_curr=10.20,
        ma5_prev=10.15,
        ma15_curr=10.10,
        ma15_prev=10.05,
        kc_upper=10.60,
        kc_middle=10.00,
        kc_middle_prev=9.95,
        kc_lower=9.40,
        atr=0.2,
        macro_trend="BULLISH",
        ma_cross_count_8=0,
    )
    assert MasterGateFunnel.is_profit_lock_reentry(m_long_too_high, "LONG") is True

    # 3. 滿足條件的空單重進場
    # KC 中軌向下: 9.9 < 10.0
    # MA5 順向側: ma5=9.8 <= ma15=9.9
    # 價格回踩受壓 MA5 收陰: open=9.85, high=9.90, close=9.75, quote=9.75
    # 防貼軌: kc_lower=9.4, quote >= 9.4 + 0.15*0.2 = 9.43, atr=0.2
    m_short = MarketSnapshot(
        symbol="BTC/USDT",
        quote=9.75,
        open_price=9.85,
        high_price=9.90,
        low_price=9.70,
        close_price=9.75,
        ma3_curr=9.78,
        ma3_prev=9.82,
        ma5_curr=9.80,
        ma5_prev=9.85,
        ma15_curr=9.90,
        ma15_prev=9.95,
        kc_upper=10.40,
        kc_middle=9.90,
        kc_middle_prev=9.95,
        kc_lower=9.40,
        atr=0.2,
        macro_trend="BEARISH",
        ma_cross_count_8=0,
    )
    assert MasterGateFunnel.is_profit_lock_reentry(m_short, "SHORT") is True
    priority_trigger_short = MasterGateFunnel.priority_channel(m_short, "SHORT")
    assert priority_trigger_short == "TRIGGER_PROFIT_LOCK_REENTRY_SHORT"

    # 4. 外軌距離不再阻擋已確認的空頭延續接回
    m_short_too_low = MarketSnapshot(
        symbol="BTC/USDT",
        quote=9.41,  # 低於 kc_lower + 0.15*atr (9.43)
        open_price=9.80,
        high_price=9.85,
        low_price=9.40,
        close_price=9.41,
        ma3_curr=9.45,
        ma3_prev=9.55,
        ma5_curr=9.80,
        ma5_prev=9.85,
        ma15_curr=9.90,
        ma15_prev=9.95,
        kc_upper=10.40,
        kc_middle=9.90,
        kc_middle_prev=9.95,
        kc_lower=9.40,
        atr=0.2,
        macro_trend="BEARISH",
        ma_cross_count_8=0,
    )
    assert MasterGateFunnel.is_profit_lock_reentry(m_short_too_low, "SHORT") is True
