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
        "ema7": [1.001, 0.999],  # 前一根在上方，當根下穿中軌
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

    # 結構穿回原方向 (ema7 > mid3) -> 作廢，且不影響 BTC/USDT
    df3_reverted = pd.DataFrame({"kc_middle": [1.000, 1.000], "ema7": [0.999, 1.002]})
    ok_inv, c_inv, _, _ = evaluate_pending_reversal_entry("龙虾/USDT", _mk_1m(t0 + 60_000, 1.001), df3_reverted, None, 1.001)
    assert ok_inv is False and c_inv == "PENDING_REV_STRUCTURE_INVALIDATED"
    assert get_pending_reversal("龙虾/USDT") is None
    assert get_pending_reversal("BTC/USDT") is not None

    # 逾時作廢 (bars_elapsed = 4 > max_wait_bars = 3)
    ok_exp, c_exp, _, _ = evaluate_pending_reversal_entry("BTC/USDT", _mk_1m(t0 + 240_000, 1.001), df3_reverted, None, 1.001)
    assert ok_exp is False and c_exp == "PENDING_REV_EXPIRED"
    assert get_pending_reversal("BTC/USDT") is None


def test_ema7_vs_ema3_switch_5m_tie_exit_in_flight_and_defense_priority():
    """驗證 3M EMA7/EMA3 切換、5M EMA7 貼線保守歸類、平倉未完成不誤開、與既有硬止損防守不衝突。"""
    clear_all_pending_reversals()
    t0 = 1_700_000_000_000

    # 1. 3M EMA7 vs EMA3 切換
    df3_dual = pd.DataFrame({
        "close": [1.002, 0.998],
        "kc_middle": [1.000, 1.000],
        "ema7": [1.001, 0.999],  # EMA7 下穿
        "ema3": [1.002, 1.001],  # EMA3 尚未下穿
    })
    assert detect_3m_ema3_kc_mid_cross(df3_dual, fast_span=7) == "SHORT"
    assert detect_3m_ema3_kc_mid_cross(df3_dual, fast_span=3) is None

    # 2. 原倉位平倉未完成 (exit_in_flight=True) -> 禁止誤開反向倉且不丟失狀態
    register_pending_reversal("龙虾/USDT", "SHORT", trigger_bar_ts=t0, max_wait_bars=4)
    df5_tie = pd.DataFrame({"close": [0.999, 0.999], "ema7": [0.999, 0.999]})
    ok_inf, c_inf, _, _ = evaluate_pending_reversal_entry(
        "龙虾/USDT", _mk_1m(t0 + 60_000, 0.999), df3_dual, df5_tie, 0.999, exit_in_flight=True,
    )
    assert ok_inf is False and c_inf == "PENDING_REV_WAIT_CLOSE_COMPLETE"
    assert get_pending_reversal("龙虾/USDT") is not None

    # 3. 貼齊 5M EMA7 (quote == ema7_5m) -> 保守歸類為逆 5M 減碼倉 (0.5x)
    ok_tie, c_tie, sz_tie, _ = evaluate_pending_reversal_entry(
        "龙虾/USDT", _mk_1m(t0 + 60_000, 0.999), df3_dual, df5_tie, 0.999, exit_in_flight=False,
    )
    assert ok_tie is True and c_tie == "PENDING_REV_PASS_COUNTER_5M_REDUCED" and sz_tie == 0.5

    # 4. 既有硬止損 (-8% ROE) 優先於 A 方案轉向平倉，且不誤登記 PendingReversal
    pos_sl = {"side": "LONG", "entry_price": 1.020, "leverage": 5.0, "extra": {}}
    reason_sl, _, meta_sl = evaluate_lobster_three_layer_exit(_mk_1m(t0 + 60_000, 0.998), pos_sl, 0.998, frame_3m=df3_dual)
    assert reason_sl == "EXIT_HARD_SL_ROE_8PCT"
    assert "register_pending_reversal_side" not in meta_sl


def test_should_register_pending_reversal_policy():
    """驗證僅轉向平倉與大瀑布急衝平倉登記 PendingReversal；硬止損、保本、鎖利不誤登記。"""
    from core.services.pending_reversal_gate import should_register_pending_reversal

    assert should_register_pending_reversal("EXIT_3M_EMA3_KC_MID_REVERSAL_LONG", "LONG") == "SHORT"
    assert should_register_pending_reversal("EXIT_INTRABAR_WATERFALL_SHORT", "SHORT") == "LONG"
    assert should_register_pending_reversal("EXIT_HARD_SL_ROE_8PCT", "LONG") is None
    assert should_register_pending_reversal("EXIT_PLAN_B_BREAKEVEN_GUARD", "SHORT") is None
    assert should_register_pending_reversal("EXIT_TRAILING_PROFIT_LOCK", "LONG") is None


def test_5m_ema7_ema10_regime_profit_lock_watch_and_startup_sync():
    """驗證 5M EMA7/10 量化門檻(REDUCE/BLOCK)、鎖利後 3 根 3M 觀察視窗、與重啟真實倉位同步。"""
    from core.services.pending_reversal_gate import (
        PLAN_A_CONFIG,
        STATE_FLAT,
        STATE_IN_POSITION,
        STATE_PENDING_REVERSAL,
        check_profit_lock_watch_upgrade,
        evaluate_5m_ema7_ema10_regime,
        get_symbol_state,
        record_profit_lock_watch,
        sync_symbol_state_on_startup,
    )

    clear_all_pending_reversals()

    # 1. 5M EMA7/EMA10 順風 (1.0x) vs 逆風/鈍化 (REDUCE 0.4x vs BLOCK 0.0x)
    df5_bull = pd.DataFrame({
        "close": [1.000, 1.005],
        "ema7": [1.0020, 1.0040],   # slope +0.20% >= 0.02%, spread +0.20% >= 0.05%
        "ema10": [1.0010, 1.0020],
    })
    ok_a, c_a, sz_a, _ = evaluate_5m_ema7_ema10_regime(df5_bull, "LONG")
    assert ok_a is True and c_a == "PASS_5M_ALIGNED" and sz_a == 1.0

    # 逆風做空：REDUCE 模式 -> 0.4x；BLOCK 模式 -> 禁開
    ok_r, c_r, sz_r, _ = evaluate_5m_ema7_ema10_regime(df5_bull, "SHORT", config={**PLAN_A_CONFIG, "counter_5m_mode": "REDUCE"})
    assert ok_r is True and c_r == "REDUCE_5M_COUNTER" and sz_r == 0.40
    ok_b, c_b, sz_b, _ = evaluate_5m_ema7_ema10_regime(df5_bull, "SHORT", config={**PLAN_A_CONFIG, "counter_5m_mode": "BLOCK"})
    assert ok_b is False and c_b == "BLOCK_5M_FILTER" and sz_b == 0.0

    # 2. 鎖利平多後 3 根 3M K 棒內出現 3M EMA7 下穿 -> 升級 PENDING_REVERSAL；逾時 (>3 根) 退回 FLAT
    t0 = 1_700_000_000_000
    df3_cross_dn = pd.DataFrame({"close": [1.002, 0.998], "kc_middle": [1.000, 1.000], "ema7": [1.001, 0.999]})
    record_profit_lock_watch("龙虾/USDT", "LONG", trigger_bar_ts=t0)
    assert get_symbol_state("龙虾/USDT") == STATE_FLAT
    pr_up = check_profit_lock_watch_upgrade("龙虾/USDT", df3_cross_dn, curr_ts_ms=t0 + 2 * 180_000)
    assert pr_up is not None and pr_up.target_side == "SHORT"
    assert get_symbol_state("龙虾/USDT") == STATE_PENDING_REVERSAL

    # 逾時 (4 根 3M K 棒 > 3) -> 不升級，維持 FLAT
    record_profit_lock_watch("BTC/USDT", "LONG", trigger_bar_ts=t0)
    pr_exp = check_profit_lock_watch_upgrade("BTC/USDT", df3_cross_dn, curr_ts_ms=t0 + 4 * 180_000)
    assert pr_exp is None and get_symbol_state("BTC/USDT") == STATE_FLAT

    # 3. 服務重啟狀態同步：有真實持倉 -> IN_POSITION 且清空殘留 PendingReversal；無持倉 -> FLAT
    assert sync_symbol_state_on_startup("龙虾/USDT", position_amt=1200.0) == STATE_IN_POSITION
    assert get_pending_reversal("龙虾/USDT") is None
    assert sync_symbol_state_on_startup("龙虾/USDT", position_amt=0.0) == STATE_FLAT


def test_true_pivot_reversal_confirm_symmetric():
    """驗證真谷底平空／真峰頂平多自動登記反手試單：不破底/頂即放行(順5M 1.0x / 逆5M 0.5x)，破底/頂作廢。"""
    from core.services.pending_reversal_gate import (
        evaluate_true_pivot_reversal_confirm,
        should_register_pending_reversal,
    )

    clear_all_pending_reversals()
    assert should_register_pending_reversal("EXIT_TRUE_VALLEY_PIVOT_SHORT", "SHORT") == "LONG"
    assert should_register_pending_reversal("EXIT_TRUE_PEAK_PIVOT_LONG", "LONG") == "SHORT"

    t0 = 1_700_000_000_000
    register_pending_reversal("龙虾/USDT", "LONG", trigger_bar_ts=t0, max_wait_bars=4)
    df1_ok = pd.DataFrame({"timestamp": [t0 + 60_000], "open": [0.994], "high": [0.997], "low": [0.993], "close": [0.996]})
    df5_bear = pd.DataFrame({"close": [1.005], "ema7": [1.002]})
    ok, code, sz, _ = evaluate_true_pivot_reversal_confirm("龙虾/USDT", df1_ok, df5_bear, 0.996, pivot_extreme_price=0.990)
    assert ok is True and code == "PENDING_REV_PASS_COUNTER_5M_REDUCED" and sz == 0.5

    # 破谷底新低 (0.988 < 0.990) -> 立即作廢
    register_pending_reversal("龙虾/USDT", "LONG", trigger_bar_ts=t0, max_wait_bars=4)
    df1_brk = pd.DataFrame({"timestamp": [t0 + 60_000], "open": [0.992], "high": [0.993], "low": [0.988], "close": [0.989]})
    ok_b, code_b, sz_b, _ = evaluate_true_pivot_reversal_confirm("龙虾/USDT", df1_brk, df5_bear, 0.989, pivot_extreme_price=0.990)
    assert ok_b is False and code_b == "PENDING_REV_STRUCTURE_INVALIDATED" and sz_b == 0.0
