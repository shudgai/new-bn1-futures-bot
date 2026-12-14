from types import SimpleNamespace
import pandas as pd
import pytest

from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit


def _make_df1(side: str, *, close: float, open_px: float, ema5: float, mid: float = 1.000):
    return pd.DataFrame({
        "timestamp": [1000, 2000, 3000, 4000],
        "open": [1.000, 1.000, open_px, close],
        "high": [1.005, 1.005, max(open_px, close) + 0.001, close + 0.001],
        "low": [0.995, 0.995, min(open_px, close) - 0.001, close - 0.001],
        "close": [1.000, 1.000, close, close],
        "kc_middle": [mid, mid, mid, mid],
        "kc_upper": [mid + 0.020, mid + 0.020, mid + 0.020, mid + 0.020],
        "kc_lower": [mid - 0.020, mid - 0.020, mid - 0.020, mid - 0.020],
        "ema5": [1.000, 1.000, ema5, ema5],
        "atr": [0.004, 0.004, 0.004, 0.004],
        "is_closed": [True, True, True, False],
    })


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_peak_intrabar_trail_50pct_immediate_exit(side):
    """peak_net_roe >= +4.0% 且盤中回吐超 50% -> 免等收線立即 EXIT_PEAK_INTRABAR_TRAIL_*。"""
    s = 1.0 if side == "LONG" else -1.0
    # 5x leverage, 0.1% round-trip fee = 0.5% ROE fee.
    # entry=1.000, current=1.0064 (LONG) -> gross ROE = +3.2%, net ROE = +2.7% (<= 6.5% * 0.5 = 3.25%)
    pos = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 6.5, "_peak_roi_pos_key": "0"})
    curr_px = 1.000 + 0.0064 * s
    df1 = _make_df1(side, close=curr_px, open_px=curr_px - 0.001 * s, ema5=curr_px - 0.001 * s)
    df5 = pd.DataFrame({"kc_middle": [1.000 - 0.002 * s, 1.000 - 0.001 * s, 1.000], "is_closed": [True, True, True]})
    reason, ratio, _ = evaluate_lobster_three_layer_exit(df1, pos, curr_px, frame_5m=df5)
    assert reason == f"EXIT_PEAK_INTRABAR_TRAIL_{side}"
    assert ratio == 1.0


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_peak_ema5_reversal_after_2_bars(side):
    """持倉滿 2 根且 peak_net_roe >= +3.0%，收線破 EMA5 變色且淨利 >= +0.5% -> EXIT_PEAK_EMA5_REVERSAL_*。"""
    s = 1.0 if side == "LONG" else -1.0
    # current=1.005 (LONG) -> gross +2.5%, net +2.0% (>= 0.5%), peak=5.2%, bars_held_1m=3
    curr_px = 1.000 + 0.005 * s
    pos = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 5.2, "_peak_roi_pos_key": "0", "bars_held_1m": 3})
    # LONG: 陰線 (close < open) 且 close < ema5; SHORT: 陽線 (close > open) 且 close > ema5
    df1 = _make_df1(side, close=curr_px, open_px=curr_px + 0.002 * s, ema5=curr_px + 0.001 * s)
    df5 = pd.DataFrame({"kc_middle": [1.000 - 0.002 * s, 1.000 - 0.001 * s, 1.000], "is_closed": [True, True, True]})
    reason, ratio, _ = evaluate_lobster_three_layer_exit(df1, pos, curr_px, frame_5m=df5)
    assert reason == f"EXIT_PEAK_EMA5_REVERSAL_{side}"
    assert ratio == 1.0


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_profit_giveback_1m_mid_and_early_htf_protection(side):
    """peak >= +2.5% 回吐至 <= +0.5% 破 1M 中軌 -> 保本平倉；peak < +2.5% 初期小回踩仍受 5M 棕色線護航。"""
    s = 1.0 if side == "LONG" else -1.0
    # 1. peak = 5.2%, current = 1.000 - 0.001 * s (net ROE < 0.5%) 且破 1M 中軌與 EMA5 -> EXIT_PROFIT_GIVEBACK_1M_MID_*
    curr_px = 1.000 - 0.001 * s
    pos_gb = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 5.2, "_peak_roi_pos_key": "0"})
    df1 = _make_df1(side, close=curr_px, open_px=1.000, ema5=1.000, mid=1.000)
    df5 = pd.DataFrame({"kc_middle": [1.000 - 0.005 * s, 1.000 - 0.004 * s, 1.000 - 0.003 * s], "is_closed": [True, True, True]})
    reason, ratio, _ = evaluate_lobster_three_layer_exit(df1, pos_gb, curr_px, frame_5m=df5)
    assert reason == f"EXIT_PROFIT_GIVEBACK_1M_MID_{side}"
    assert ratio == 1.0

    # 2. peak = 1.0% (< 2.5%) 初期小回踩 -> 不觸發鎖利，仍由 5M 棕色線護航 (HOLD_HTF_TREND_PROTECTED)
    pos_early = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 1.0, "_peak_roi_pos_key": "0"})
    reason2, _, _ = evaluate_lobster_three_layer_exit(df1, pos_early, curr_px, frame_5m=df5)
    assert reason2 is None
    assert pos_early.extra.get("htf_hold_status") in {"HOLD_HTF_TREND_PROTECTED", "HOLD_CONSOLIDATION_HTF_PROTECTED"}
