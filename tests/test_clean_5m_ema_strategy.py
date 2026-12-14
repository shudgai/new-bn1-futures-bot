import os
from types import SimpleNamespace
import pandas as pd
import pytest

from core.services.entry_firewall import (
    evaluate_pure_5m_ema_mid_entry,
    persist_entry_timestamp,
    persist_exit_outcome,
    clear_entry_rate_history,
    clear_loss_cooldown,
)
from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit


def _make_entry_frames(side: str):
    s = 1.0 if side == "LONG" else -1.0
    df5 = pd.DataFrame({
        "kc_middle": [100.0, 100.0 + 0.05 * s, 100.0 + 0.12 * s],
        "atr": [0.5, 0.5, 0.5],
    })
    df1 = pd.DataFrame({
        "open": [100.0, 100.0 + 0.10 * s, 100.0 + 0.15 * s],
        "close": [100.0, 100.0 + 0.15 * s, 100.0 + 0.35 * s],
        "ema5": [100.0, 100.0 + 0.15 * s, 100.0 + 0.25 * s],
        "atr": [0.2, 0.2, 0.2],
    })
    return df1, df5, float(df1["close"].iloc[-1])


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_pure_5m_ema_entry_gates_and_spread_daily_loss(side, tmp_path):
    s = 1.0 if side == "LONG" else -1.0
    state_file = str(tmp_path / "risk_state.json")
    sym = f"TEST_PURE_{side}/USDT"
    clear_entry_rate_history(sym)
    clear_loss_cooldown(sym)

    df1, df5, quote = _make_entry_frames(side)
    # 1. 標準合格開倉
    ok, code, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, quote, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok is True and code == f"PERMIT_PURE_5M_EMA_{side}"

    # 2. 5M EMA 中軌含 NaN -> BLOCK_5M_EMA_MID_NOT_READY
    df5_nan = df5.copy()
    df5_nan.loc[2, "kc_middle"] = float("nan")
    ok_n, code_n, _, _ = evaluate_pure_5m_ema_mid_entry(side, df1, df5_nan, quote, symbol=sym, now_ts=10000.0, state_path=state_file)
    assert ok_n is False and code_n == "BLOCK_5M_EMA_MID_NOT_READY"

    # 3. 5M EMA 中軌走平 -> BLOCK_5M_EMA_MID_FLAT
    df5_flat = pd.DataFrame({"kc_middle": [100.0, 100.0, 100.0], "atr": [0.5, 0.5, 0.5]})
    ok_f, code_f, _, _ = evaluate_pure_5m_ema_mid_entry(side, df1, df5_flat, quote, symbol=sym, now_ts=10000.0, state_path=state_file)
    assert ok_f is False and code_f == "BLOCK_5M_EMA_MID_FLAT"

    # 4. 離 5M EMA 中軌過遠 (> 1.8 * 5M_ATR = 0.9) -> BLOCK_5M_EMA_MID_OVEREXTENDED
    df1_far = df1.copy()
    df1_far.loc[2, "close"] = 100.0 + 1.5 * s
    ok_o, code_o, _, _ = evaluate_pure_5m_ema_mid_entry(side, df1_far, df5, float(df1_far["close"].iloc[-1]), symbol=sym, now_ts=10000.0, state_path=state_file)
    assert ok_o is False and code_o == "BLOCK_5M_EMA_MID_OVEREXTENDED"

    # 5. 盤口價差過寬 -> BLOCK_SPREAD_TOO_WIDE
    ok_sp, code_sp, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, quote, symbol=sym, now_ts=10000.0, bid_price=quote - 0.15, ask_price=quote + 0.15, state_path=state_file,
    )
    assert ok_sp is False and code_sp == "BLOCK_SPREAD_TOO_WIDE"

    # 6. 持久化單日 -8.0% 熔斷（模擬重啟後仍生效）
    persist_exit_outcome(sym, side, -12.5, now_ts=10000.0, state_path=state_file)  # -12.5 / 150 = -8.33% <= -8.0%
    ok_dl, code_dl, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, quote, symbol=sym, now_ts=11000.0, daily_starting_balance=150.0, state_path=state_file,
    )
    assert ok_dl is False and code_dl == "BLOCK_DAILY_MAX_LOSS"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_fast_medium_slow_three_exits(side):
    s = 1.0 if side == "LONG" else -1.0

    def _df1(close_px, open_px, ema5_px, ema5_prev, mid_px=1.000, ts=3000):
        return pd.DataFrame({
            "timestamp": [1000, 2000, ts, ts + 1000],
            "open": [1.000, 1.000, open_px, close_px],
            "high": [1.005, 1.005, max(open_px, close_px) + 0.001, close_px + 0.001],
            "low": [0.995, 0.995, min(open_px, close_px) - 0.001, close_px - 0.001],
            "close": [1.000, 1.000, close_px, close_px],
            "kc_middle": [mid_px, mid_px, mid_px, mid_px],
            "kc_upper": [mid_px + 0.020, mid_px + 0.020, mid_px + 0.020, mid_px + 0.020],
            "kc_lower": [mid_px - 0.020, mid_px - 0.020, mid_px - 0.020, mid_px - 0.020],
            "ema5": [1.000, ema5_prev, ema5_px, ema5_px],
            "atr": [0.004, 0.004, 0.004, 0.004],
            "is_closed": [True, True, True, False],
        })

    df5_aligned = pd.DataFrame({"kc_middle": [1.000 - 0.005 * s, 1.000 - 0.004 * s, 1.000 - 0.003 * s], "is_closed": [True, True, True]})

    # 1. 快出口 A: peak >= +4.0% 回吐超 45% (current <= peak * 0.55) -> EXIT_PEAK_INTRABAR_TRAIL
    px_f1 = 1.000 + 0.005 * s  # net ROE = +2.0% <= 4.2% * 0.55 (2.31%)
    pos_f1 = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 4.2, "_peak_roi_pos_key": "0"})
    r1, _, _ = evaluate_lobster_three_layer_exit(_df1(px_f1, px_f1, px_f1, px_f1), pos_f1, px_f1, frame_5m=df5_aligned)
    assert r1 == f"EXIT_PEAK_INTRABAR_TRAIL_{side}"

    # 2. 快出口 B: peak >= +3.5%, 滿 2 根, 反色收破 EMA5, net >= +0.5% -> EXIT_PEAK_EMA5_REVERSAL
    px_f2 = 1.000 + 0.0055 * s  # net ROE = +2.25%
    pos_f2 = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 3.6, "_peak_roi_pos_key": "0", "bars_held_1m": 2})
    r2, _, _ = evaluate_lobster_three_layer_exit(_df1(px_f2, px_f2 + 0.002 * s, px_f2 + 0.001 * s, px_f2 + 0.002 * s), pos_f2, px_f2, frame_5m=df5_aligned)
    assert r2 == f"EXIT_PEAK_EMA5_REVERSAL_{side}"

    # 3. 中出口: peak >= +2.0%, 回吐至 <= +0.3%, 破 1M 中軌 + EMA5 拐頭 -> EXIT_PROFIT_GIVEBACK_1M_MID
    px_m = 1.000 - 0.001 * s  # net ROE < 0.3%
    pos_m = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 2.2, "_peak_roi_pos_key": "0"})
    r3, _, _ = evaluate_lobster_three_layer_exit(_df1(px_m, 1.000, 1.000 - 0.001 * s, 1.000), pos_m, px_m, frame_5m=df5_aligned)
    assert r3 == f"EXIT_PROFIT_GIVEBACK_1M_MID_{side}"

    # 4. 慢出口: 5M EMA 中軌斜率反轉 -> EXIT_5M_EMA_MID_BREAK
    df5_rev = pd.DataFrame({"kc_middle": [1.000 - 0.002 * s, 1.000 - 0.001 * s, 1.000 - 0.002 * s], "is_closed": [True, True, True]})
    pos_s = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 0.5, "_peak_roi_pos_key": "0"})
    r4, _, _ = evaluate_lobster_three_layer_exit(_df1(1.000, 1.000, 1.000, 1.000), pos_s, 1.000, frame_5m=df5_rev)
    assert r4 == f"EXIT_5M_EMA_MID_BREAK_{side}"

    # 5. 慢出口: 連續 6 根未創新高/新低且 5M 中軌走平 -> EXIT_CONSOLIDATION_TIMEOUT
    df5_flat = pd.DataFrame({"kc_middle": [1.000 - 0.003 * s, 1.000 - 0.003 * s, 1.000 - 0.003 * s], "is_closed": [True, True, True]})
    pos_to = SimpleNamespace(
        side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0,
        extra={"peak_net_roi_pct": 0.5, "_peak_roi_pos_key": "0", "best_extreme_px": 1.05 if s > 0 else 0.95, "stagnant_bars_count": 5},
    )
    r5, _, _ = evaluate_lobster_three_layer_exit(_df1(1.000, 1.000, 1.000, 1.000, ts=9000), pos_to, 1.000, frame_5m=df5_flat)
    assert r5 == f"EXIT_CONSOLIDATION_TIMEOUT_{side}"
