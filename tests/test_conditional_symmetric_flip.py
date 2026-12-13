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
