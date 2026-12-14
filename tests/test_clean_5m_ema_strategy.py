from types import SimpleNamespace
import pandas as pd
import pytest

from core.services.entry_firewall import (
    evaluate_pure_5m_ema_mid_entry,
    persist_entry_timestamp,
    persist_exit_outcome,
    clear_entry_rate_history,
    clear_loss_cooldown,
    check_loss_cooldown_reason,
)
from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit


def _make_entry_frames(side: str):
    s = 1.0 if side == "LONG" else -1.0
    df5 = pd.DataFrame({
        "kc_middle": [100.0, 100.0 + 0.05 * s, 100.0 + 0.12 * s],
        "ema5": [100.0, 100.0 + 0.08 * s, 100.0 + 0.18 * s],
        "atr": [0.5, 0.5, 0.5],
    })
    df1 = pd.DataFrame({
        "open": [100.0, 100.0 + 0.10 * s, 100.0 + 0.40 * s],  # 故意設為換手小反色 K 棒，驗證不死卡 1M 顏色
        "high": [100.2, 100.2, 100.0 + 0.42 * s if s > 0 else 100.0 - 0.30 * 1.0],
        "low": [99.8, 99.8, 100.0 + 0.30 * 1.0 if s > 0 else 100.0 - 0.42 * 1.0],
        "close": [100.0, 100.0 + 0.15 * s, 100.0 + 0.35 * s],
        "atr": [0.2, 0.2, 0.2],
    })
    return df1, df5, float(df1["close"].iloc[-1])


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_dynamic_5m_entry_bypass_rate_limit_wick_guard_and_2loss_cooldown(side, tmp_path):
    s = 1.0 if side == "LONG" else -1.0
    state_file = str(tmp_path / "risk_state.json")
    sym = f"TEST_DYN_{side}/USDT"
    clear_entry_rate_history(sym)
    clear_loss_cooldown(sym)

    df1, df5, quote = _make_entry_frames(side)

    # 1. 換手反色 1M 小 K + 5M 強趨勢 -> 放行（不死卡 1M 顏色）
    ok, code, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, quote, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok is True and code == f"PERMIT_PURE_5M_EMA_{side}"

    # 2. 超過 30m 頻率上限 (2 筆)，但處於 5M 強趨勢 -> 動態豁免 BYPASS_RATE_LIMIT_STRONG_TREND
    persist_entry_timestamp(sym, now_ts=9500.0, state_path=state_file)
    persist_entry_timestamp(sym, now_ts=9800.0, state_path=state_file)
    ok_bp, code_bp, _, meta_bp = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, quote, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok_bp is True and meta_bp.get("rate_limit_bypass") == "BYPASS_RATE_LIMIT_STRONG_TREND"

    # 3. 盤整期 (5M 走平) + 超過頻率上限 -> BLOCK_RATE_LIMIT_MAX_TRADES
    df5_flat = pd.DataFrame({"kc_middle": [100.0, 100.0, 100.0], "ema5": [100.0, 100.0, 100.0], "atr": [0.5, 0.5, 0.5]})
    ok_rl, code_rl, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5_flat, quote, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok_rl is False and code_rl == "BLOCK_RATE_LIMIT_MAX_TRADES"

    # 4. 長上影阻力 (LONG) / 長下影支撐 (SHORT) > 1.5 倍實體 -> 攔截
    df1_wick = df1.copy()
    if side == "LONG":
        df1_wick.loc[2, "high"] = float(df1_wick.loc[2, "open"]) + 0.50
    else:
        df1_wick.loc[2, "low"] = float(df1_wick.loc[2, "open"]) - 0.50
    ok_w, code_w, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1_wick, df5, quote, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok_w is False and code_w == ("BLOCK_LONG_UPPER_WICK_RESISTANCE" if side == "LONG" else "BLOCK_SHORT_LOWER_WICK_SUPPORT")

    # 5. 硬性冷卻僅在連虧 2 筆觸發（單筆虧損或獲利不鎖單）
    persist_exit_outcome(sym, side, -1.0, now_ts=10000.0, state_path=state_file)
    assert check_loss_cooldown_reason(sym, now_ts=10010.0)[0] is False
    persist_exit_outcome(sym, side, -1.0, now_ts=10020.0, state_path=state_file)
    assert check_loss_cooldown_reason(sym, now_ts=10030.0)[0] is True


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_dynamic_5m_core_exit_holds_1m_pullback_and_exits_on_5m_turn(side):
    s = 1.0 if side == "LONG" else -1.0

    def _df1(close_px):
        return pd.DataFrame({
            "timestamp": [1000, 2000, 3000, 4000],
            "open": [1.000, 1.000, close_px, close_px],
            "high": [1.005, 1.005, close_px + 0.001, close_px + 0.001],
            "low": [0.995, 0.995, close_px - 0.001, close_px - 0.001],
            "close": [1.000, 1.000, close_px, close_px],
            "kc_middle": [1.000, 1.000, 1.000, 1.000],
            "kc_upper": [1.020, 1.020, 1.020, 1.020],
            "kc_lower": [0.980, 0.980, 0.980, 0.980],
            "atr": [0.004, 0.004, 0.004, 0.004],
            "is_closed": [True, True, True, False],
        })

    # 1. 5M KC 中軌與 5M EMA5 仍同向 -> 1M 回踩破 1M 中軌不洗盤，繼續抱單 (HOLD_HTF_TREND_PROTECTED)
    df5_hold = pd.DataFrame({
        "kc_middle": [1.000 - 0.005 * s, 1.000 - 0.004 * s, 1.000 - 0.003 * s],
        "ema5": [1.000 - 0.003 * s, 1.000 - 0.002 * s, 1.000 - 0.001 * s],
        "is_closed": [True, True, True],
    })
    pos_h = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 2.5, "_peak_roi_pos_key": "0"})
    r_hold, _, _ = evaluate_lobster_three_layer_exit(_df1(1.000 - 0.001 * s), pos_h, 1.000 - 0.001 * s, frame_5m=df5_hold)
    assert r_hold is None
    assert pos_h.extra.get("htf_hold_status") == "HOLD_HTF_TREND_PROTECTED"

    # 2. 5M EMA5 正式反向拐頭且 1M 收盤實體破 5M EMA5 -> EXIT_5M_EMA5_TURN_*
    df5_turn = df5_hold.copy()
    df5_turn["ema5"] = [1.000 - 0.002 * s, 1.000 - 0.001 * s, 1.000 - 0.0025 * s]
    r_turn, _, _ = evaluate_lobster_three_layer_exit(_df1(1.000 - 0.003 * s), pos_h, 1.000 - 0.003 * s, frame_5m=df5_turn)
    assert r_turn == f"EXIT_5M_EMA5_TURN_{side}"

    # 3. 價格實體收破 5M KC 中軌 -> EXIT_5M_EMA_MID_BREAK_*
    r_brk, _, _ = evaluate_lobster_three_layer_exit(_df1(1.000 - 0.006 * s), pos_h, 1.000 - 0.006 * s, frame_5m=df5_hold)
    assert r_brk == f"EXIT_5M_EMA_MID_BREAK_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_leading_5m_ema5_3m_kc_trigger_and_no_chase_filter(side, tmp_path):
    """5M EMA5 + 3M KC 中軌領先觸發（5M KC 中軌走平也可提前啟動）；距 5M EMA5 > 0.35% 攔截防追高/追空。"""
    s = 1.0 if side == "LONG" else -1.0
    state_file = str(tmp_path / "risk_state_lead.json")
    sym = f"TEST_LEAD_{side}/USDT"
    clear_entry_rate_history(sym)
    clear_loss_cooldown(sym)

    # 5M KC 中軌尚在走平 (100.0 -> 100.0)，但 5M EMA5 + 3M KC 中軌已領先轉向
    df5 = pd.DataFrame({
        "kc_middle": [100.0, 100.0, 100.0],
        "ema5": [100.0, 100.0 + 0.05 * s, 100.0 + 0.12 * s],
        "atr": [0.5, 0.5, 0.5],
    })
    df3 = pd.DataFrame({"kc_middle": [100.0, 100.0 + 0.04 * s, 100.0 + 0.10 * s]})
    c_ok = 100.0 + 0.25 * s  # 距 5M EMA5 (100.12) = 0.13% <= 0.35%
    df1 = pd.DataFrame({
        "open": [100.0, 100.0, 100.0 + 0.15 * s],
        "high": [100.2, 100.2, c_ok + 0.02 if s > 0 else 100.0 - 0.14],
        "low": [99.8, 99.8, 100.0 + 0.14 if s > 0 else c_ok - 0.02],
        "close": [100.0, 100.0 + 0.10 * s, c_ok],
        "kc_upper": [101.0, 101.0, 101.0],
        "kc_lower": [99.0, 99.0, 99.0],
        "atr": [0.2, 0.2, 0.2],
    })
    ok, code, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1, df5, c_ok, closed_3m=df3, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok is True and code == f"PERMIT_PURE_5M_EMA_{side}"

    # 乖離 > 0.35% -> BLOCKED_OVEREXTENDED_NO_CHASE_*
    c_chase = 100.0 + 0.60 * s  # 距 5M EMA5 (100.12) = 0.48% > 0.35%
    df1_chase = df1.copy()
    df1_chase.loc[2, "close"] = c_chase
    ok_ch, code_ch, _, _ = evaluate_pure_5m_ema_mid_entry(
        side, df1_chase, df5, c_chase, closed_3m=df3, symbol=sym, now_ts=10000.0, state_path=state_file,
    )
    assert ok_ch is False and code_ch == f"BLOCKED_OVEREXTENDED_NO_CHASE_{side}"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_two_stage_dynamic_exit_stage1_hold_vs_stage2_exhaustion(side):
    """階段一(未脫離成本) 5M 護航不洗盤；階段二(已進入波段獲利區) 連續反向/吞噬破 1M 中軌與 EMA5 立即鎖利。"""
    s = 1.0 if side == "LONG" else -1.0
    df5_aligned = pd.DataFrame({
        "kc_middle": [1.000 - 0.005 * s, 1.000 - 0.004 * s, 1.000 - 0.003 * s],
        "ema5": [1.000 - 0.003 * s, 1.000 - 0.002 * s, 1.000 - 0.001 * s],
        "is_closed": [True, True, True],
    })
    # 連續 2 根反向 K 棒且收破 1M KC 中軌 (1.000) 與 EMA5 (1.000)
    c1 = 1.000 - 0.002 * s
    df1_rev2 = pd.DataFrame({
        "timestamp": [1000, 2000, 3000, 4000],
        "open": [1.000, 1.000 + 0.001 * s, 1.000, c1],
        "high": [1.005, 1.005, 1.002, 1.002],
        "low": [0.995, 0.995, 0.997, 0.997],
        "close": [1.000, 1.000 - 0.0005 * s, c1, c1],
        "kc_middle": [1.000, 1.000, 1.000, 1.000],
        "kc_upper": [1.020, 1.020, 1.020, 1.020],
        "kc_lower": [0.980, 0.980, 0.980, 0.980],
        "ema5": [1.000, 1.000, 1.000, 1.000],
        "atr": [0.004, 0.004, 0.004, 0.004],
        "is_closed": [True, True, True, False],
    })

    # 階段一：剛進場尚未脫離成本 (high_water == entry, peak=0.2%) -> 5M 護航繼續抱單
    pos_s1 = SimpleNamespace(side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0, extra={"peak_net_roi_pct": 0.2, "_peak_roi_pos_key": "0"})
    r1, _, _ = evaluate_lobster_three_layer_exit(df1_rev2, pos_s1, c1, frame_5m=df5_aligned)
    assert r1 is None
    assert pos_s1.extra.get("htf_hold_status") == "HOLD_HTF_TREND_PROTECTED"

    # 階段二：曾衝出明顯波段獲利 (high_water = 1.000 + 0.008 * s >= 1.2 * 0.004) -> 立即高檔鎖利平倉
    pos_s2 = SimpleNamespace(
        side=side, entry_price=1.000, amount=100.0, qty=100.0, leverage=5.0,
        extra={"peak_net_roi_pct": 2.8, "_peak_roi_pos_key": "0", "high_water_price": 1.000 + 0.008 * s},
    )
    r2, _, _ = evaluate_lobster_three_layer_exit(df1_rev2, pos_s2, c1, frame_5m=df5_aligned)
    assert r2 == f"EXIT_HIGH_ZONE_MOMENTUM_EXHAUSTION_{side}"
