"""
Unit tests for Squeeze Breakout optimizations, MA15 lag tolerance, and meme wick thresholds.
"""
import math
import pytest
import pandas as pd
from core.gates.master_gate_funnel import (
    MasterGateFunnel,
    MarketSnapshot,
    MEME_SQUEEZE_RELATIVE_RATIO,
)
from core.gates.meme_coin_gate import MEME_ENTRY_CODES


def make_snapshot(
    symbol="龙虾/USDT",
    side="LONG",
    is_closed=True,
    open_price=0.01460,
    close_price=0.01475,
    high_price=0.01476,
    low_price=0.01459,
    ma5_curr=0.01465,
    ma5_prev=0.01462,
    ma15_curr=0.01461,
    ma15_prev=0.01460,
    kc_upper=0.01470,
    kc_middle=0.01461,
    kc_middle_prev=0.01460,
    kc_lower=0.01452,
    atr=0.00004,
    macro_trend="BULLISH",
    kc_width_max_20=0.00080,  # 當前寬度 0.00018 <= 0.25 * 0.00080 (0.00020)，構成擠壓
    **kwargs
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        quote=close_price,
        open_price=open_price,
        close_price=close_price,
        high_price=high_price,
        low_price=low_price,
        ma3_curr=ma5_curr,
        ma3_prev=ma5_prev,
        ma5_curr=ma5_curr,
        ma5_prev=ma5_prev,
        ma15_curr=ma15_curr,
        ma15_prev=ma15_prev,
        kc_upper=kc_upper,
        kc_middle=kc_middle,
        kc_middle_prev=kc_middle_prev,
        kc_lower=kc_lower,
        atr=atr,
        macro_trend=macro_trend,
        ma_cross_count_8=1,
        is_closed=is_closed,
        kc_width_max_20=kc_width_max_20,
        **kwargs
    )


# -------------------------------------------------------------------------
# A. Squeeze Breakout 多單與 FOMO 豁免
# -------------------------------------------------------------------------
def test_squeeze_breakout_long_exempts_ceiling_fomo():
    # 當前寬度 0.00018 <= 0.25 * 0.00080 (0.00020)，滿足擠壓狀態
    # 收盤價突破 KC_Upper (0.01470)，且高於 KC_Upper + 0.8 * ATR (0.014732)，若無豁免將觸發 CEILING_FOMO
    snap = make_snapshot(
        side="LONG",
        open_price=0.01460,
        close_price=0.01475,  # 實體 0.00015 >= 0.35 * atr (0.000014)
        high_price=0.01476,
        low_price=0.01459,
        kc_upper=0.01470,
        kc_middle=0.01461,
        kc_middle_prev=0.01460,
        kc_lower=0.01452,
        atr=0.00004,
        kc_width_max_20=0.00080,
    )
    assert MasterGateFunnel.is_squeeze_breakout(snap, "LONG") is True
    dec = MasterGateFunnel.evaluate_open_long(snap)
    assert dec.can_execute is True
    assert "BLOCKED_LONG_OVERBOUGHT_CEILING_FOMO" not in dec.reason


# -------------------------------------------------------------------------
# B. Squeeze Breakout 空單與 FOMO 豁免 (完全對稱)
# -------------------------------------------------------------------------
def test_squeeze_breakout_short_exempts_floor_fomo():
    # 當前寬度 0.00018 <= 0.25 * 0.00080，滿足擠壓
    # 實體紅 K 大跌，收盤價 0.01445 跌破 KC_Lower (0.01452) 超過 0.8 ATR，若無豁免將觸發 FLOOR_FOMO
    snap = make_snapshot(
        side="SHORT",
        open_price=0.01462,
        close_price=0.01445,
        high_price=0.01463,
        low_price=0.01444,
        ma5_curr=0.01455,
        ma5_prev=0.01460,
        ma15_curr=0.01461,
        ma15_prev=0.01462,
        kc_upper=0.01470,
        kc_middle=0.01461,
        kc_middle_prev=0.01462,
        kc_lower=0.01452,
        atr=0.00004,
        macro_trend="BEARISH",
        kc_width_max_20=0.00080,
    )
    assert MasterGateFunnel.is_squeeze_breakout(snap, "SHORT") is True
    dec = MasterGateFunnel.evaluate_open_short(snap)
    assert dec.can_execute is True
    assert "BLOCKED_SHORT_OVERSOLD_FLOOR_FOMO" not in dec.reason


# -------------------------------------------------------------------------
# C. 非擠壓寬通道 (寬通道 FOMO 保護依然有效)
# -------------------------------------------------------------------------
def test_wide_channel_ceiling_fomo_still_blocks():
    # 當前寬度 0.00050 > 0.25 * 0.00080 (0.00020)，非擠壓寬通道
    snap = make_snapshot(
        side="LONG",
        open_price=0.01480,
        close_price=0.01490,  # 超過 KC_Upper + 0.8 * ATR (0.014882)
        high_price=0.01491,
        low_price=0.01479,
        ma5_curr=0.01488,     # 離 MA5 近，bias 僅 0.13%，不觸發 MA5_BIAS_OVERHEAT
        ma5_prev=0.01485,
        ma15_curr=0.01480,
        ma15_prev=0.01478,
        kc_upper=0.01485,
        kc_middle=0.01460,
        kc_middle_prev=0.01458,
        kc_lower=0.01435,  # 寬度 0.00050
        atr=0.00004,
        kc_width_max_20=0.00080,
    )
    assert MasterGateFunnel.is_squeeze_breakout(snap, "LONG") is False
    dec = MasterGateFunnel.evaluate_open_long(snap)
    assert dec.can_execute is False
    assert dec.reason == "BLOCKED_LONG_OVERBOUGHT_CEILING_FOMO"


# -------------------------------------------------------------------------
# D. MA15 斜率微小滯後容差測試
# -------------------------------------------------------------------------
def test_ma15_lag_tolerance():
    atr = 0.00004
    # 空單強勢破位：跌破中軌，MA5 死叉向下發散
    # 測試 MA15 微幅上揚的容差 (最多 +0.05 ATR = +0.000002)
    
    # 1. 容差內 (+0.04 ATR = +0.0000016)：允許放行
    snap_ok = make_snapshot(
        side="SHORT",
        open_price=0.01462,
        close_price=0.01456,
        high_price=0.01463,
        low_price=0.01455,
        ma5_curr=0.01458,
        ma5_prev=0.01462,
        ma15_curr=0.0146116,  # 比 prev 0.0146100 高出 0.0000016 (+0.04 ATR)
        ma15_prev=0.0146100,
        kc_upper=0.01470,
        kc_middle=0.01460,
        kc_middle_prev=0.01461,
        kc_lower=0.01450,
        atr=atr,
        macro_trend="BEARISH",
        kc_width_max_20=0.00080,
    )
    dec_ok = MasterGateFunnel.evaluate_open_short(snap_ok)
    assert dec_ok.reason != "BLOCKED_SHORT_BY_MA15_UPWARD_SLOPE"

    # 2. 邊界精確允許 (+0.05 ATR = +0.0000020)
    snap_edge = make_snapshot(
        side="SHORT",
        open_price=0.01462,
        close_price=0.01456,
        high_price=0.01463,
        low_price=0.01455,
        ma5_curr=0.01458,
        ma5_prev=0.01462,
        ma15_curr=0.0146120,  # 剛好 +0.05 ATR
        ma15_prev=0.0146100,
        kc_upper=0.01470,
        kc_middle=0.01460,
        kc_middle_prev=0.01461,
        kc_lower=0.01450,
        atr=atr,
        macro_trend="BEARISH",
        kc_width_max_20=0.00080,
    )
    dec_edge = MasterGateFunnel.evaluate_open_short(snap_edge)
    assert dec_edge.reason != "BLOCKED_SHORT_BY_MA15_UPWARD_SLOPE"

    # 3. 超過容差 (+0.055 ATR = +0.0000022)：必須嚴格拒絕
    snap_bad = make_snapshot(
        side="SHORT",
        open_price=0.01462,
        close_price=0.01456,
        high_price=0.01463,
        low_price=0.01455,
        ma5_curr=0.01458,
        ma5_prev=0.01462,
        ma15_curr=0.0146125,  # 超過 +0.05 ATR
        ma15_prev=0.0146100,
        kc_upper=0.01470,
        kc_middle=0.01460,
        kc_middle_prev=0.01461,
        kc_lower=0.01450,
        atr=atr,
        macro_trend="BEARISH",
        kc_width_max_20=0.00080,
    )
    dec_bad = MasterGateFunnel.evaluate_open_short(snap_bad)
    assert dec_bad.can_execute is False
    assert dec_bad.reason == "BLOCKED_SHORT_BY_MA15_UPWARD_SLOPE"


# -------------------------------------------------------------------------
# E. 妖幣影線放寬與十字星保護
# -------------------------------------------------------------------------
def test_meme_wick_relaxed_and_doji_protection():
    atr = 0.00004
    # 1. 妖幣（龙虾）：上影線為實體的 1.00 倍 (小於 1.35)，應允許通過，不被避雷針誤殺
    snap_meme = make_snapshot(
        symbol="龙虾/USDT",
        side="LONG",
        open_price=0.01460,
        close_price=0.01468,  # 實體 0.00008 (>= 0.15 ATR)
        high_price=0.01476,   # 上影線 0.00008，比例 1.00 (大於 0.70 但小於 1.35)
        low_price=0.01459,
        atr=atr,
    )
    dec_meme = MasterGateFunnel.evaluate_open_long(snap_meme)
    assert dec_meme.reason != "BLOCKED_LONG_LIGHTNING_ROD_UPPER_WICK"

    # 2. 非妖幣（BTC/USDT）：上影線為實體的 1.00 倍 (大於 0.70)，仍維持 0.70 門檻阻斷
    snap_btc = make_snapshot(
        symbol="BTC/USDT",
        side="LONG",
        open_price=0.01460,
        close_price=0.01468,
        high_price=0.01476,  # 上影線/span ratio 超過非妖幣門檻
        low_price=0.01459,
        atr=atr,
    )
    dec_btc = MasterGateFunnel.evaluate_open_long(snap_btc)
    assert dec_btc.can_execute is False
    assert dec_btc.reason == "BLOCKED_LONG_LIGHTNING_ROD_UPPER_WICK"

    # 3. 妖幣上影線超過 1.35 (例如 1.50 倍)：仍然阻斷
    snap_extreme = make_snapshot(
        symbol="龙虾/USDT",
        side="LONG",
        open_price=0.01460,
        close_price=0.01464,  # 實體 0.00004
        high_price=0.01471,   # 上影線 0.00007 (比例 1.75 > 1.35)
        low_price=0.01459,
        ma5_curr=0.01462,     # 收盤價 0.01464 > ma5_curr 0.01462
        ma5_prev=0.01461,
        ma15_curr=0.01460,
        ma15_prev=0.01459,
        atr=atr,
    )
    dec_extreme = MasterGateFunnel.evaluate_open_long(snap_extreme)
    assert dec_extreme.can_execute is False
    assert dec_extreme.reason == "BLOCKED_LONG_LIGHTNING_ROD_UPPER_WICK"

    # 4. 十字星保護：實體極小 (< 0.15 ATR = 0.000006)，不得放寬門檻
    snap_doji = make_snapshot(
        symbol="龙虾/USDT",
        side="LONG",
        open_price=0.014600,
        close_price=0.014602,  # 實體 0.000002 (< 0.15 ATR)
        high_price=0.014610,   # 上影線 0.000008
        low_price=0.014598,
        atr=atr,
    )
    dec_doji = MasterGateFunnel.evaluate_open_long(snap_doji)
    assert dec_doji.can_execute is False


# -------------------------------------------------------------------------
# F. 下游鏈路驗證
# -------------------------------------------------------------------------
def test_meme_gate_entry_code_in_meme_entry_codes():
    assert "MEME_GATE_ENTRY" in MEME_ENTRY_CODES
