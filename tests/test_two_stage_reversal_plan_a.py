"""單元測試：A 方案（兩段式轉向平倉 → 等待確認 → 反向開倉）全場景驗證。"""

import pandas as pd

from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit
from core.services.pending_reversal_gate import (
    clear_all_pending_reversals,
    detect_3m_ema3_kc_mid_cross,
    evaluate_pending_reversal_entry,
    get_pending_reversal,
    register_pending_reversal,
)


def _mk_1m(ts_ms: int, close: float, mid: float = 1.000, atr: float = 0.001) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": [ts_ms - 60_000, ts_ms],
        "open": [close, close],
        "high": [close + 0.0002, close + 0.0002],
        "low": [close - 0.0002, close - 0.0002],
        "close": [close, close],
        "kc_middle": [mid, mid],
        "kc_upper": [mid + 0.010, mid + 0.010],
        "kc_lower": [mid - 0.010, mid - 0.010],
        "atr": [atr, atr],
        "is_closed": [True, True],
    })


def test_stage1_cross_exit_registers_no_direct_flip():
    """第一階段：持多時 3M EMA3 下穿黑色 3M KC 中軌 -> 先平多並回傳待登記方向 SHORT（不直接反手）。"""
    df1 = _mk_1m(1_700_000_060_000, close=1.000)
    df3_cross_dn = pd.DataFrame({
        "close": [1.002, 0.998],
        "kc_middle": [1.000, 1.000],
        "ema3": [1.001, 0.999],  # 前一根在上方，當根下穿中軌
        "is_closed": [True, True],
    })
    assert detect_3m_ema3_kc_mid_cross(df3_cross_dn) == "SHORT"
    pos = {"side": "LONG", "entry_price": 1.000, "leverage": 5.0, "extra": {}}
    reason, ratio, meta = evaluate_lobster_three_layer_exit(df1, pos, 1.000, frame_3m=df3_cross_dn)
    assert reason == "EXIT_3M_EMA3_KC_MID_REVERSAL_LONG" and ratio == 1.0
    assert meta.get("register_pending_reversal_side") == "SHORT"


def test_stage2_cooldown_deviation_converge_and_5m_sizing():
    """第二階段：冷卻等待 -> 乖離過大等待收斂 -> 順 5M 標準倉(1.0) vs 逆 5M 減碼倉(0.5) 放行並自動清除。"""
    clear_all_pending_reversals()
    t0 = 1_700_000_000_000
    register_pending_reversal("龙虾/USDT", "SHORT", trigger_bar_ts=t0, max_wait_bars=4)

    df3_short = pd.DataFrame({"kc_middle": [1.000, 1.000], "ema3": [0.999, 0.998]})
    df5_bear = pd.DataFrame({"close": [1.005, 1.002], "ema10": [1.004, 1.002]})
    df5_bull = pd.DataFrame({"close": [0.990, 0.992], "ema10": [0.991, 0.992]})

    # 1. 同根 K 棒 (bars_elapsed = 0 < 1) -> 等待冷卻
    ok0, c0, sz0, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0, 0.999), df3_short, df5_bear, 0.999)
    assert ok0 is False and c0 == "PENDING_REV_WAIT_COOLDOWN" and sz0 == 0.0

    # 2. 過 1 根但距 1M 中軌乖離過大 (3.0 ATR > 2.5 ATR) -> 等待乖離收斂
    ok1, c1, sz1, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0 + 60_000, 0.997, mid=1.000, atr=0.001), df3_short, df5_bear, 0.997)
    assert ok1 is False and c1 == "PENDING_REV_WAIT_DEVIATION_CONVERGE" and sz1 == 0.0

    # 3. 過 2 根乖離收斂回 1.0 ATR 且順 5M (0.999 < 1.002) -> 標準倉 1.0 放行並清除狀態
    ok2, c2, sz2, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0 + 120_000, 0.999, mid=1.000, atr=0.001), df3_short, df5_bear, 0.999)
    assert ok2 is True and c2 == "PENDING_REV_PASS_WITH_5M" and sz2 == 1.0
    assert get_pending_reversal("龙虾/USDT") is None

    # 4. 逆 5M 方向 (0.999 > 0.992) -> 減碼倉 0.5 放行
    register_pending_reversal("龙虾/USDT", "SHORT", trigger_bar_ts=t0, max_wait_bars=4)
    ok3, c3, sz3, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0 + 60_000, 0.999, mid=1.000, atr=0.001), df3_short, df5_bull, 0.999)
    assert ok3 is True and c3 == "PENDING_REV_PASS_COUNTER_5M_REDUCED" and sz3 == 0.5


def test_stage2_invalidation_expiry_and_symbol_isolation():
    """測試結構穿回作廢、逾時作廢、以及多幣種獨立隔離。"""
    clear_all_pending_reversals()
    t0 = 1_700_000_000_000
    register_pending_reversal("龙虾/USDT", "SHORT", trigger_bar_ts=t0, max_wait_bars=3)
    register_pending_reversal("BTC/USDT", "LONG", trigger_bar_ts=t0, max_wait_bars=3)

    # 結構穿回原方向 (ema3 > mid3) -> 作廢，且不影響 BTC/USDT
    df3_reverted = pd.DataFrame({"kc_middle": [1.000, 1.000], "ema3": [0.999, 1.002]})
    ok_inv, c_inv, _, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0 + 60_000, 1.001), df3_reverted, None, 1.001)
    assert ok_inv is False and c_inv == "PENDING_REV_STRUCTURE_INVALIDATED"
    assert get_pending_reversal("龙虾/USDT") is None
    assert get_pending_reversal("BTC/USDT") is not None

    # 逾時作廢 (bars_elapsed = 4 > max_wait_bars = 3)
    ok_exp, c_exp, _, _ = evaluate_pending_reversal_entry("BTC/USDT", _mk_1m(t0 + 240_000, 1.001), df3_reverted, None, 1.001)
    assert ok_exp is False and c_exp == "PENDING_REV_EXPIRED"
    assert get_pending_reversal("BTC/USDT") is None
