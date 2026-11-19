import math
import pytest
import pandas as pd
from core.gates.master_gate_funnel import MasterGateFunnel, MasterOpenGatekeeper, MarketSnapshot


def _build_meme_snapshot(
    symbol: str = "龙虾/USDT",
    open_p: float = 0.01460,
    close_p: float = 0.01461,
    quote: float = 0.01461,
    ma5_c: float = 0.01460,
    ma5_p: float = 0.01458,
    ma15_c: float = 0.01456,
    ma15_p: float = 0.01455,
    kc_mid: float = 0.01457,
    kc_mid_p: float = 0.01456,
    kc_up: float = 0.01465,
    kc_lo: float = 0.01449,
    atr: float = 0.000045,
    macro_trend: str = "BULLISH",
    ma_cross_8: int = 0,
) -> MarketSnapshot:
    high_p = max(open_p, close_p, quote) + 0.00001
    low_p = min(open_p, close_p, quote) - 0.00001
    return MarketSnapshot(
        symbol=symbol,
        quote=quote,
        open_price=open_p,
        close_price=close_p,
        high_price=high_p,
        low_price=low_p,
        ma3_curr=ma5_c,
        ma3_prev=ma5_p,
        ma5_curr=ma5_c,
        ma5_prev=ma5_p,
        ma15_curr=ma15_c,
        ma15_prev=ma15_p,
        kc_upper=kc_up,
        kc_middle=kc_mid,
        kc_middle_prev=kc_mid_p,
        kc_lower=kc_lo,
        atr=atr,
        macro_trend=macro_trend,
        ma_cross_count_8=ma_cross_8,
        timeframe_ms=60000.0,
        is_closed=True,
    )


def test_meme_small_body_triggers_early_long():
    # 實體僅 0.22 ATR (0.00001 / 0.000045 = 0.222)
    # 原 0.40 ATR 無法觸發，放寬後應可觸發 is_early_long
    m = _build_meme_snapshot(open_p=0.01460, close_p=0.01461, atr=0.000045)
    assert MasterGateFunnel.is_early_long(m) is True


def test_meme_room_filter_relaxed_above_80_percent():
    # 價格在 kc_pos = 85% 位置，非妖幣會被 BLOCKED_LONG_INSUFFICIENT_KC_ROOM_ANTI_CHASE
    # 妖幣放寬至 92% 應通過
    # kc_width = 0.01465 - 0.01449 = 0.00016
    # kc_lower + 0.85 * 0.00016 = 0.01449 + 0.000136 = 0.014626
    m = _build_meme_snapshot(open_p=0.01460, close_p=0.014626, quote=0.014626)
    res = MasterGateFunnel.evaluate_entry_filters(m, "LONG")
    assert res.reason != "BLOCKED_LONG_INSUFFICIENT_KC_ROOM_ANTI_CHASE"


def test_meme_ma15_extension_relaxed():
    # 價格距 MA15 = 1.4 ATR，原 1.0 ATR 會被擋，妖幣放寬至 1.8 ATR 應通過
    # ma15 = 0.01450, close = 0.014563 (差 0.000063 / 0.000045 = 1.4 ATR)
    m = _build_meme_snapshot(
        open_p=0.01455, close_p=0.014563, quote=0.014563,
        ma15_c=0.01450, ma15_p=0.01449,
        atr=0.000045,
    )
    res = MasterGateFunnel.evaluate_entry_filters(m, "LONG")
    assert res.reason != "BLOCKED_LONG_MA15_EXTENSION_1_ATR"


def test_meme_flat_doji_not_blocked_as_directional_candle():
    # 當根為平開平收十字星 (open == close == 0.01460)，但均線向上且最新報價微升 (quote >= open)
    m = _build_meme_snapshot(open_p=0.01460, close_p=0.01460, quote=0.01460)
    dec = MasterOpenGatekeeper.validate_open_signal(m, "LONG")
    assert dec.reason != "BLOCKED_LONG_DIRECTIONAL_CANDLE"


def test_meme_chop_8_exempt_when_slopes_aligned():
    # 8 根內有 3 次交叉，但當前 MA5 已向上發散大於 MA15，妖幣不應觸發 VETO_MA5_MA15_CHOP_8
    m = _build_meme_snapshot(ma_cross_8=3, ma5_c=0.01462, ma5_p=0.01460, ma15_c=0.01456, ma15_p=0.01455)
    blocked, reason = MasterGateFunnel.evaluate_market_blacklist(m)
    assert reason != "VETO_MA5_MA15_CHOP_8"
