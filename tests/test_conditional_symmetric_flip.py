import pandas as pd
import pytest

from core.services.entry_firewall import (
    evaluate_conditional_symmetric_flip,
    record_trade_exit_outcome,
)


def _make_frames(target_side: str, *, htf_aligned: bool = True, ema5_center: bool = False, narrow_kc: bool = False):
    s = 1.0 if target_side == "LONG" else -1.0
    kc_half = 0.0005 if narrow_kc else 0.015
    ema5_offset = 0.0005 * s if ema5_center else 0.004 * s
    df1 = pd.DataFrame({
        "open": [1.000, 1.000 - 0.001 * s, 1.000 + 0.001 * s],
        "high": [1.002, 1.002, 1.007 if s > 0 else 1.001],
        "low": [0.998, 0.998, 0.999 if s > 0 else 0.993],
        "close": [1.000, 1.000 - 0.001 * s, 1.000 + 0.006 * s],
        "kc_middle": [1.000, 1.000, 1.000 + 0.001 * s],
        "kc_upper": [1.000 + kc_half, 1.000 + kc_half, 1.000 + kc_half],
        "kc_lower": [1.000 - kc_half, 1.000 - kc_half, 1.000 - kc_half],
        "ema5": [1.000, 1.000 + 0.001 * s, 1.000 + ema5_offset],
        "atr": [0.004, 0.004, 0.004],
    })
    if htf_aligned:
        df5 = pd.DataFrame({"kc_middle": [1.000 - 0.002 * s, 1.000 - 0.001 * s, 1.000]})
    else:
        df5 = pd.DataFrame({"kc_middle": [1.000 + 0.003 * s, 1.000 + 0.002 * s, 1.000 + 0.001 * s]})
    return df1, df5, float(df1["close"].iloc[-1])


@pytest.mark.parametrize("exited_side,target_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_symmetric_flip_permitted_on_structural_reversal(exited_side, target_side):
    """結構反轉平倉 + 5M 趨勢確認 + 防火牆通過 -> 同根 K 線直接反手放行。"""
    df1, df5, quote = _make_frames(target_side, htf_aligned=True)
    ok, code, _, meta = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_OK/USDT", now_ts=5000.0,
    )
    assert ok is True
    assert code == f"PERMIT_SYMMETRIC_FLIP_{target_side}"
    assert meta["flip_side"] == target_side


@pytest.mark.parametrize("exited_side,target_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_symmetric_flip_blocked_on_non_reversal_exits(exited_side, target_side):
    """純移動鎖利或緊急風控止損 -> 只平倉、禁止反手。"""
    df1, df5, quote = _make_frames(target_side, htf_aligned=True)
    for reason in (f"EMERGENCY_STEP_LOCK_T1_{exited_side}", f"EMERGENCY_HTF_SPIKE_EXIT_{exited_side}"):
        ok, code, _, _ = evaluate_conditional_symmetric_flip(
            exited_side, reason, df1, df5, quote, symbol="TEST_FLIP_NR/USDT", now_ts=5000.0,
        )
        assert ok is False
        assert code == f"FLIP_{target_side}_BLOCKED_NON_REVERSAL"


@pytest.mark.parametrize("exited_side,target_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_symmetric_flip_blocked_on_htf_opposing(exited_side, target_side):
    """5M 中軌趨勢未轉向 -> 攔截逆勢反手。"""
    df1, df5, quote = _make_frames(target_side, htf_aligned=False)
    ok, code, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_HTF/USDT", now_ts=5000.0,
    )
    expected = "FLIP_LONG_BLOCKED_HTF_BEARISH" if target_side == "LONG" else "FLIP_SHORT_BLOCKED_HTF_BULLISH"
    assert ok is False
    assert code == expected


@pytest.mark.parametrize("exited_side,target_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_symmetric_flip_blocked_by_firewall_or_cooldown(exited_side, target_side):
    """±8% 盤整中心區、不足 2x 手續費、或連虧冷卻期 -> 攔截反手。"""
    # 1. ±8% 盤整中心區
    df1_c, df5_c, q_c = _make_frames(target_side, htf_aligned=True, ema5_center=True)
    ok1, code1, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1_c, df5_c, q_c,
        symbol="TEST_FLIP_FW1/USDT", now_ts=5000.0,
    )
    assert ok1 is False and code1 == f"FLIP_{target_side}_BLOCKED_FIREWALL"

    # 2. 不足 2.0x 手續費極窄通道
    df1_n, df5_n, q_n = _make_frames(target_side, htf_aligned=True, narrow_kc=True)
    ok2, code2, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1_n, df5_n, q_n,
        symbol="TEST_FLIP_FW2/USDT", now_ts=5000.0,
    )
    assert ok2 is False and code2 == f"FLIP_{target_side}_BLOCKED_FIREWALL"

    # 3. 連虧冷卻期
    sym_cd = f"TEST_FLIP_CD_{target_side}/USDT"
    record_trade_exit_outcome(sym_cd, "LONG", -2.0, now_ts=4800.0)
    record_trade_exit_outcome(sym_cd, "SHORT", -2.0, now_ts=4900.0)
    df1_ok, df5_ok, q_ok = _make_frames(target_side, htf_aligned=True)
    ok3, code3, _, meta3 = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1_ok, df5_ok, q_ok,
        symbol=sym_cd, now_ts=5000.0,
    )
    assert ok3 is False and code3 == f"FLIP_{target_side}_BLOCKED_FIREWALL"
    assert meta3.get("sub_reason") == "COOLDOWN_CONSECUTIVE_LOSS"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_kc_mid_same_side_allows_opposing_slope_and_blocks_wrong_candle(side):
    """1M KC 中軌同側即可放行（即使中軌斜率仍逆向），但紅K禁多／綠K禁空／未站上中軌禁開。"""
    from core.services.entry_firewall import evaluate_symmetric_dual_channel_early_entry
    s = 1.0 if side == "LONG" else -1.0
    df1, df5, quote = _make_frames(side, htf_aligned=True)
    # 故意讓 1M KC 中軌斜率逆向（LONG 時 mid 仍微幅向下；SHORT 時 mid 仍微幅向上）
    df1["kc_middle"] = [1.000 + 0.002 * s, 1.000 + 0.001 * s, 1.000]
    ok, code, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1, df5, quote)
    assert ok is True

    # 陰陽線逆勢（或十字線）-> BLOCK_LONG_BEARISH_CANDLE / BLOCK_SHORT_BULLISH_CANDLE
    df1_doji = df1.copy()
    df1_doji.loc[2, "open"] = df1_doji.loc[2, "close"]
    ok_d, code_d, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_doji, df5, quote)
    assert ok_d is False
    assert code_d == ("BLOCK_LONG_BEARISH_CANDLE" if side == "LONG" else "BLOCK_SHORT_BULLISH_CANDLE")

    # EMA5 未站上/跌破 1M KC 中軌 -> BLOCK_LONG_BELOW_1M_KC_MID / BLOCK_SHORT_ABOVE_1M_KC_MID
    df1_mid = df1.copy()
    df1_mid.loc[2, "ema5"] = 1.000 - 0.001 * s
    ok_m, code_m, _, _ = evaluate_symmetric_dual_channel_early_entry(side, df1_mid, df5, quote)
    assert ok_m is False
    assert code_m == ("BLOCK_LONG_BELOW_1M_KC_MID" if side == "LONG" else "BLOCK_SHORT_ABOVE_1M_KC_MID")


@pytest.mark.parametrize("exited_side,target_side", [("SHORT", "LONG"), ("LONG", "SHORT")])
def test_symmetric_flip_unclosed_same_bar_limit_and_reset_metadata(exited_side, target_side):
    """原倉未歸零、本地帳本未清空、同根重複反手、超時/手動平倉皆攔截；放行時重算餘額並重置峰值與標記。"""
    df1, df5, quote = _make_frames(target_side, htf_aligned=True)
    # 1. 原持倉未歸零 / 本地帳本未清空
    ok_u1, code_u1, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_SAFE/USDT", now_ts=5000.0, position_amt=10.0,
    )
    assert ok_u1 is False and code_u1 == f"FLIP_{target_side}_BLOCKED_UNCLOSED_POS"

    ok_u2, code_u2, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_SAFE/USDT", now_ts=5000.0, local_ledger_cleared=False,
    )
    assert ok_u2 is False and code_u2 == f"FLIP_{target_side}_BLOCKED_UNCLOSED_POS"

    # 2. 單根 K 線已反手 1 次
    ok_sb, code_sb, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_SAFE/USDT", now_ts=5000.0, current_bar_ts=1797150000, last_flip_bar_ts=1797150000,
    )
    assert ok_sb is False and code_sb == f"FLIP_{target_side}_BLOCKED_SAME_BAR_LIMIT"

    # 3. 超時/手動平倉黑名單
    ok_to, code_to, _, _ = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_SLOPE_STALL_EXIT_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_SAFE/USDT", now_ts=5000.0,
    )
    assert ok_to is False and code_to == f"FLIP_{target_side}_BLOCKED_NON_REVERSAL"

    # 4. 放行時回傳重算可用餘額名義倉位、重置峰值與「反手買多/反手賣空」標籤
    ok_go, code_go, _, meta_go = evaluate_conditional_symmetric_flip(
        exited_side, f"EMERGENCY_HTF_LINE_BREAK_{exited_side}", df1, df5, quote,
        symbol="TEST_FLIP_SAFE/USDT", now_ts=5000.0, current_bar_ts=1797150060, last_flip_bar_ts=1797150000,
        available_balance=120.0, leverage=5.0, safety_buffer_ratio=0.92,
    )
    assert ok_go is True and code_go == f"PERMIT_SYMMETRIC_FLIP_{target_side}"
    assert meta_go["reset_profit_lock_state"] is True and meta_go["reset_peak_roi"] == 0.0
    assert meta_go["recomputed_notional"] == round(120.0 * 0.92 * 5.0, 4)
    assert meta_go["chart_label"] == ("反手買多" if target_side == "LONG" else "反手賣空")


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_tier3_exit_candle_color_hold_and_release(side):
    """第三層平倉：多單遇綠K/十字線暫緩平多 (HOLD_LONG_ON_GREEN_CANDLE)，轉紅K立刻平多；空單嚴格對稱。"""
    from types import SimpleNamespace
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit

    s = 1.0 if side == "LONG" else -1.0
    pos = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, extra={})
    # 5M 棕色線已走平/逆向，進入第三層 1M 中軌平倉判斷；且 EMA5 脫離 ±8% 中心區
    df5 = pd.DataFrame({
        "kc_middle": [1.000, 1.000, 1.000 - 0.002 * s],
        "is_closed": [True, True, True],
    })
    # 1. 收盤已破 1M 中軌且 EMA5 已拐頭，但 K 線為延續色（LONG 綠K / SHORT 紅K）-> 暫緩平倉
    c_exit = 1.000 - 0.004 * s
    df1_hold = pd.DataFrame({
        "timestamp": [1000, 2000, 3000, 4000],
        "open": [1.000, 1.000, c_exit - 0.001 * s, c_exit],  # bar 2 為延續色 (LONG: c > o; SHORT: c < o)
        "high": [1.005, 1.005, max(c_exit, c_exit - 0.001 * s) + 0.001, c_exit + 0.001],
        "low": [0.995, 0.995, min(c_exit, c_exit - 0.001 * s) - 0.001, c_exit - 0.001],
        "close": [1.000, 1.000 - 0.001 * s, c_exit, c_exit],
        "kc_middle": [1.000, 1.000, 1.000, 1.000],
        "kc_upper": [1.015, 1.015, 1.015, 1.015],
        "kc_lower": [0.985, 0.985, 0.985, 0.985],
        "ema5": [1.000, 1.000 - 0.002 * s, 1.000 - 0.004 * s, 1.000 - 0.004 * s],
        "atr": [0.004, 0.004, 0.004, 0.004],
        "is_closed": [True, True, True, False],
    })
    res_hold = evaluate_lobster_three_layer_exit(df1_hold, pos, c_exit, frame_5m=df5)
    assert res_hold[0] is None
    assert pos.extra.get("htf_hold_status") == ("HOLD_LONG_ON_GREEN_CANDLE" if side == "LONG" else "HOLD_SHORT_ON_RED_CANDLE")

    # 2. 後續出現變色 K 棒（LONG 紅K / SHORT 綠K）-> 立即解除限制執行平倉
    df1_exit = df1_hold.copy()
    df1_exit.loc[2, "open"] = c_exit + 0.002 * s  # LONG: o > c (紅K); SHORT: o < c (綠K)
    res_exit = evaluate_lobster_three_layer_exit(df1_exit, pos, c_exit, frame_5m=df5)
    assert res_exit[0] == f"EMERGENCY_1M_MID_CROSS_{side}"
