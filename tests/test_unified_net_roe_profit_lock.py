"""
tests/test_unified_net_roe_profit_lock.py
=========================================
驗證共享淨 ROE 鎖利規則：
1. 淨 ROE 達 +5% 時啟動，初始保護線為 0%。
2. 峰值淨 ROE 達 +10% 後，保護線為峰值減 3 個百分點。
3. 保護線只會收緊，持倉識別碼變更時不沿用舊持倉狀態。
5. 驗證項目包含：
   - +4.9% 不啟動鎖利
   - 首次達到 +5% 時啟動但不平倉
   - 峰值低於 +10% 時保護線為 0%，達 +10% 後採 3 個百分點回撤線
   - 最高 +30%，目前 +28% 不得觸發
   - 創新高後立即推升鎖利線
   - 多單 LONG 與空單 SHORT 完全對稱符合
   - 重啟後能恢復同一筆持倉的鎖利狀態
   - 新交易不繼承舊交易的最高 ROE
   - 硬止損（-3 ATR）優先觸發
   - 浮點數精度與邊界值測試
   - ExitGate.evaluate 主交易流程整合驗證
"""
import copy
import math
import pytest
import pandas as pd

from core.services.exits.net_roe_profit_lock import (
    tiered_net_roe_floor,
    has_reached_net_roe_floor,
    calculate_net_roe_pct,
    evaluate_net_roe_profit_lock,
    NET_ROE_LOCK_START_PCT,
    DEFAULT_LOCK_CONFIG,
)
from core.gates.unified_pipeline_gates import ExitGate
from core.services.data_pipeline import MarketDataSnapshot
from core.services.exits.peak_trailing_exit import STATE_KEYS
from core.services.execution_manager import ExecutionManager


def _price_for_net_roe(side: str, target_roe_pct: float, entry: float = 100.0, leverage: float = 5.0) -> float:
    from core.config import SLIPPAGE_PCT, TAKER_FEE_RATE
    sign = 1.0 if side == "LONG" else -1.0
    target_pnl = (target_roe_pct / 100.0) * (entry / leverage)
    p = (target_pnl + entry * (sign + TAKER_FEE_RATE)) / (sign - TAKER_FEE_RATE - SLIPPAGE_PCT)
    return p


# ── 1. +4.9% 不啟動鎖利 ──
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_sub_threshold_4_9_does_not_arm(side):
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": side,
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    price_4_9 = _price_for_net_roe(side, 4.9, entry=entry, leverage=5.0)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(pos, price_4_9, side)
    
    assert should_exit is False
    assert reason is None
    assert meta["profit_lock_active"] is False
    assert meta["profit_lock_floor"] is None
    assert math.isclose(meta["current_net_roe"], 4.9, abs_tol=0.05)


# ── 2. 首次達到 +5% 時啟動鎖利但不立即平倉 ──
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_first_hit_5_percent_arms_without_exit(side):
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": side,
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    price_5_1 = _price_for_net_roe(side, 5.1, entry=entry, leverage=5.0)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(pos, price_5_1, side)
    
    assert should_exit is False, "剛達啟動門檻時不得因啟動動作本身立即平倉"
    assert meta["profit_lock_active"] is True
    assert math.isclose(meta["profit_lock_floor"], 0.0, abs_tol=0.05)
    assert pos["profit_lock_active"] is True
    assert math.isclose(pos["peak_net_roe"], 5.1, abs_tol=0.05)


# ── 3. 規範表格各階段案例：達到最高 ROE 後回吐至底線觸發平倉 ──
@pytest.mark.parametrize(
    ("peak_roe", "expected_floor"),
    [
        (5.1, 0.0),
        (9.9, 0.0),
        (10.1, 7.1),
        (15.1, 12.1),
        (20.1, 17.1),
        (22.1, 19.1),
        (30.1, 27.1),
        (50.1, 47.1),
    ],
)
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_table_cases_trigger_at_exact_giveback(peak_roe, expected_floor, side):
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": side,
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    price_peak = _price_for_net_roe(side, peak_roe, entry=entry, leverage=5.0)
    evaluate_net_roe_profit_lock(pos, price_peak, side)
    
    assert pos["profit_lock_active"] is True
    assert math.isclose(pos["peak_net_roe"], peak_roe, abs_tol=0.05)
    
    # 價格回吐至底線 expected_floor
    price_trigger = _price_for_net_roe(
        side, expected_floor - 0.01, entry=entry, leverage=5.0,
    )
    should_exit, reason, meta = evaluate_net_roe_profit_lock(pos, price_trigger, side)
    
    assert should_exit is True, f"最高 +{peak_roe}% 降至 +{expected_floor}% 必須觸發平倉"
    assert reason == "EXIT_BY_NET_ROE_PROFIT_LOCK"
    assert math.isclose(meta["profit_lock_floor"], expected_floor, abs_tol=0.05)


# ── 4. 最高 +30%，目前 +28% 時不得觸發 ──
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_highest_30_current_28_does_not_trigger(side):
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": side,
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    price_30 = _price_for_net_roe(side, 30.0, entry=entry, leverage=5.0)
    evaluate_net_roe_profit_lock(pos, price_30, side)
    
    price_28 = _price_for_net_roe(side, 28.0, entry=entry, leverage=5.0)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(pos, price_28, side)
    
    assert should_exit is False, "最高 +30% 目前 +28%（底線為 26%）不得觸發"
    assert meta["profit_lock_active"] is True
    assert math.isclose(meta["profit_lock_floor"], 27.0, abs_tol=0.05)


# ── 5. 創新高後，鎖利線立即依新高更新 ──
def test_new_high_immediately_updates_floor():
    entry = 100.0
    pos = {
        "symbol": "ETH/USDT",
        "side": "LONG",
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
        "position_uid": "eth-position",
    }
    
    # 1. 達 5% -> 啟動 0% 保護線
    p5 = _price_for_net_roe("LONG", 5.1, entry=entry, leverage=5.0)
    evaluate_net_roe_profit_lock(pos, p5)
    assert math.isclose(pos["peak_net_roe"], 5.1, abs_tol=0.05)
    assert math.isclose(pos["profit_lock_floor"], 0.0, abs_tol=0.05)

    # 2. 創高達 10% -> 保護線更新至 7%
    p10 = _price_for_net_roe("LONG", 10.1, entry=entry, leverage=5.0)
    evaluate_net_roe_profit_lock(pos, p10)
    assert math.isclose(pos["peak_net_roe"], 10.1, abs_tol=0.05)
    assert math.isclose(pos["profit_lock_floor"], 7.1, abs_tol=0.05)
    
    # 3. 創高達 16% -> 保護線立即上推至 13% (16 - 3)
    p16 = _price_for_net_roe("LONG", 16.1, entry=entry, leverage=5.0)
    evaluate_net_roe_profit_lock(pos, p16)
    assert math.isclose(pos["peak_net_roe"], 16.1, abs_tol=0.05)
    assert math.isclose(pos["profit_lock_floor"], 13.1, abs_tol=0.05)
    
    # 4. 回吐至 13.5%（高於 13%）不觸發
    p13_5 = _price_for_net_roe("LONG", 13.5, entry=entry, leverage=5.0)
    exit_13_5, _, _ = evaluate_net_roe_profit_lock(pos, p13_5)
    assert exit_13_5 is False
    
    # 5. 回吐低於 13.1% 保護線時觸發
    p13_0 = _price_for_net_roe("LONG", 13.0, entry=entry, leverage=5.0)
    exit_13_0, reason, meta = evaluate_net_roe_profit_lock(pos, p13_0)
    assert exit_13_0 is True
    assert reason == "EXIT_BY_NET_ROE_PROFIT_LOCK"


# ── 6. 浮點數精度與邊界值測試 ──
def test_floating_point_precision_boundaries():
    # 舊版 tiered helper 已停用；鎖利狀態由 evaluate_net_roe_profit_lock 管理。
    assert tiered_net_roe_floor(7.9999999) == (None, 0)
    assert tiered_net_roe_floor(8.0) == (None, 0)
    # 邊界值相等判定
    assert has_reached_net_roe_floor(4.000000001, 4.0) is True
    assert has_reached_net_roe_floor(4.0, 4.0) is True
    assert has_reached_net_roe_floor(4.0001, 4.0) is False


# ── 7. 重啟後能恢復同一筆持倉的鎖利狀態 ──
def test_restart_state_restoration():
    original_pos = {
        "symbol": "BTC/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5.0,
        "position_uid": "btc-position",
        "net_roe_profit_lock_state": {
            "position_uid": "btc-position",
            "peak_net_roe": 22.0,
            "profit_lock_floor": 19.0,
            "profit_lock_active": True,
            "profit_lock_stage": 2,
            "profit_lock_version": "NET_ROE_V2",
        },
    }
    
    reloaded_pos = copy.deepcopy(original_pos)
    p19 = _price_for_net_roe("LONG", 19.0, entry=100.0, leverage=5.0)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(reloaded_pos, p19)
    
    assert should_exit is True
    assert reason == "EXIT_BY_NET_ROE_PROFIT_LOCK"
    assert math.isclose(meta["peak_net_roe"], 22.0, abs_tol=0.05)
    assert math.isclose(meta["profit_lock_floor"], 19.0, abs_tol=0.05)


# ── 8. 新交易不繼承舊交易的最高 ROE ──
def test_new_trade_does_not_inherit_old_trade_peak():
    class DummyAccount:
        def __init__(self):
            self.position_meta = {
                "BTC/USDT": {
                    "three_tier_net_roe_lock_state": {"peak_net_roe_pct": 30.0, "armed": True},
                    "highest_net_roe": 30.0,
                    "profit_lock_armed": True,
                }
            }
            self.positions = {}

    account = DummyAccount()
    pos_meta = account.position_meta.get("BTC/USDT", {})
    pos_meta.pop("three_tier_net_roe_lock_state", None)
    pos_meta.pop("highest_net_roe", None)
    pos_meta.pop("profit_lock_armed", None)
    
    new_pos = {
        "symbol": "BTC/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5.0,
        "position_uid": "new-position",
        "net_roe_profit_lock_state": {
            "position_uid": "old-position",
            "peak_net_roe": 30.0,
            "profit_lock_floor": 27.0,
            "profit_lock_active": True,
            "profit_lock_stage": 2,
        },
    }
    account.positions["BTC/USDT"] = new_pos
    
    p4_9 = _price_for_net_roe("LONG", 4.9, entry=100.0, leverage=5.0)
    should_exit, reason, meta = evaluate_net_roe_profit_lock(new_pos, p4_9)
    
    assert should_exit is False
    assert meta["profit_lock_active"] is False
    assert meta["peak_net_roe"] < 5.0
    assert new_pos["net_roe_profit_lock_state"]["position_uid"] == "new-position"


# ── 9. ExitGate.evaluate 主交易流程整合驗證 ──
def test_exit_gate_requires_confirmed_pivot_for_ordinary_profit_lock():
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": "LONG",
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    # 1. 建立峰值；尚未觸及帳戶毛 ROI 鎖利線。
    p20 = _price_for_net_roe("LONG", 20.0, entry=entry, leverage=5.0)
    snap20 = {
        "symbol": "BTC/USDT",
        "current_price": p20,
        "atr": 1.0,
        "kc_upper": 110.0,
        "kc_middle": 100.0,
        "kc_lower": 90.0,
        "kc_middle_slope": 0.01,
        "macro_trend": "BULLISH",
    }
    should_exit_20, _, meta20 = ExitGate.evaluate(pos, snap20)
    assert should_exit_20 is False
    
    # 2. 即使觸及一般鎖利線，沒有已確認真峰谷仍不得平倉。
    p13 = _price_for_net_roe("LONG", 13.0, entry=entry, leverage=5.0)
    snap13 = {
        "symbol": "BTC/USDT",
        "current_price": p13,
        "atr": 1.0,
        "kc_upper": 110.0,
        "kc_middle": 100.0,
        "kc_lower": 90.0,
        "kc_middle_slope": 0.01,
        "macro_trend": "BULLISH",
    }
    should_exit_13, reason_13, meta13 = ExitGate.evaluate(pos, snap13)
    
    assert should_exit_13 is False, "未確認真峰谷前，普通鎖利不得提前平倉"
    assert reason_13 == "VETO_HOLD"
    assert meta13["exit_policy"] == "5M_TRUE_PIVOT_REQUIRED"


# ── 10. 硬止損優先級不受影響 ──
def test_hard_stop_loss_has_absolute_priority():
    entry = 100.0
    pos = {
        "symbol": "BTC/USDT",
        "side": "LONG",
        "entry_price": entry,
        "qty": 1.0,
        "leverage": 5.0,
        "margin": 20.0,
    }
    loss_price = 96.0
    snap = {
        "symbol": "BTC/USDT",
        "current_price": loss_price,
        "atr": 1.0,
        "kc_upper": 105.0,
        "kc_middle": 100.0,
        "kc_lower": 95.0,
        "kc_middle_slope": -0.01,
        "macro_trend": "BEARISH",
    }
    should_exit, reason, meta = ExitGate.evaluate(pos, snap)
    assert should_exit is True
    assert reason == "CIRCUIT_BREAKER_HARD_SL"
