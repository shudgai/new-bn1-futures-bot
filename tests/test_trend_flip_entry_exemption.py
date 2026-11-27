import logging
from types import SimpleNamespace

import pandas as pd

from core.ai_advisor import get_qwen_trading_engine_prompt
from core.services.paper_dual_trend_policy import paper_entry_problem
from core.services.strategies.unified_entry_strategy import (
    NORMAL_MA15_BIAS_MAX_ATR,
    TREND_FLIP_MA15_BIAS_MAX_ATR,
    evaluate_closed_entry,
    evaluate_ma15_bias_protection,
)


def _build_flip_frame(
    *,
    side: str,
    bias_atr: float = 1.60,
    htf_trend: str = "DOWNTREND",
    tangled: bool = False,
    last_bar_breakout: bool = True,
) -> pd.DataFrame:
    """Build a 17-bar 1m DataFrame where five-line MAs still lag behind a sharp reversal."""
    base_ts = 1_700_000_000_000
    rows = []
    atr = 0.50
    for i in range(15):
        # Prior bars drift opposite or sideways so MA5/MA15 lag
        c = 100.0 + (i * 0.05 if side == "SHORT" else -i * 0.05)
        if tangled:
            c = 100.0 + (0.04 if i % 2 == 0 else -0.04)
        rows.append({
            "timestamp": base_ts + i * 60_000,
            "open": c - 0.02,
            "high": c + 0.05,
            "low": c - 0.05,
            "close": c,
            "ma3": c,
            "ma5": c + (0.02 if side == "SHORT" else -0.02),
            "ma15": c + (0.05 if side == "SHORT" else -0.05),
            "kc_middle": c + (0.01 if side == "SHORT" else -0.01),
            "kc_upper": c + 0.80,
            "kc_lower": c - 0.80,
            "atr": atr,
            "is_closed": True,
        })

    # Bar 15 (latest closed bar): sharp reversal breakout with lagging MA15/MA5
    prev_close = rows[-1]["close"]
    if last_bar_breakout:
        if side == "SHORT":
            ma15 = 100.80
            c_close = ma15 - bias_atr * atr
            # 0.35 * atr body so it does NOT rely on MOMENTUM_GUILLOTINE (>= 0.85 ATR)
            c_open = c_close + 0.35 * atr
            kc_mid = c_close + 0.10
            ma3 = c_close + 0.05
            # Make MA5 >= MA15 intentionally to confirm 5-line resonance is NOT aligned
            ma5 = ma15 + 0.05
        else:
            ma15 = 99.20
            c_close = ma15 + bias_atr * atr
            c_open = c_close - 0.35 * atr
            kc_mid = c_close - 0.10
            ma3 = c_close - 0.05
            # Make MA5 <= MA15 intentionally to confirm 5-line resonance is NOT aligned
            ma5 = ma15 - 0.05
    else:
        ma15 = 100.00
        c_open = prev_close
        c_close = 100.01 if side == "SHORT" else 99.99
        kc_mid = 100.00
        ma5 = 100.02 if side == "SHORT" else 99.98
        ma3 = 100.01 if side == "SHORT" else 99.99

    rows.append({
        "timestamp": base_ts + 15 * 60_000,
        "open": c_open,
        "high": max(c_open, c_close) + 0.05,
        "low": min(c_open, c_close) - 0.05,
        "close": c_close,
        "ma3": ma3,
        "ma5": ma5,
        "ma15": ma15,
        "kc_middle": kc_mid,
        "kc_upper": kc_mid + 1.20,
        "kc_lower": kc_mid - 1.20,
        "atr": atr,
        "is_closed": True,
    })

    # Bar 16 (forming live bar)
    rows.append({
        "timestamp": base_ts + 16 * 60_000,
        "open": c_close,
        "high": c_close + 0.05,
        "low": c_close - 0.05,
        "close": c_close,
        "ma3": ma3,
        "ma5": ma5,
        "ma15": ma15,
        "kc_middle": kc_mid,
        "kc_upper": kc_mid + 1.20,
        "kc_lower": kc_mid - 1.20,
        "atr": atr,
        "is_closed": False,
    })

    frame = pd.DataFrame(rows)
    frame.attrs["timeframe_ms"] = 60_000
    frame.attrs["htf_trend"] = htf_trend
    frame.attrs["symbol"] = "龙虾/USDT"
    return frame


def test_long_to_short_sharp_reversal_exempts_lagging_ma_and_bias(caplog):
    """情境 1：平多轉空急跌 — 大週期翻空 + 收盤破中軌 + 間隔 >=1 根 K 線，即使五線未齊且乖離 1.6x ATR 仍放行。"""
    caplog.set_level(logging.INFO)
    frame = _build_flip_frame(side="SHORT", bias_atr=1.60, htf_trend="DOWNTREND")
    # Previous CLOSE_LONG happened on bar 14 (1 full closed bar ago vs bar 15)
    close_long_ts = int(frame.iloc[14]["timestamp"])
    account = SimpleNamespace(
        trades=[{"symbol": "龙虾/USDT", "action": "CLOSE_LONG", "id": close_long_ts}]
    )
    ok, code, info = evaluate_closed_entry(
        frame,
        "SHORT",
        price=float(frame.iloc[15]["close"]),
        account=account,
        symbol="龙虾/USDT",
        htf_trend="DOWNTREND",
    )
    assert ok is True
    assert code == "CLOSED_TREND_FLIP_BREAKOUT_SHORT"
    assert info["trend_flip_exempt"] is True
    assert info["bias_reason"] == "TREND_FLIP_EXEMPT"
    assert any("TREND_FLIP_EXEMPT" in rec.message for rec in caplog.records)
    assert paper_entry_problem(
        frame, "SHORT", quote=float(frame.iloc[15]["close"]),
        account=account, htf_trend="DOWNTREND",
    ) is None


def test_short_to_long_sharp_reversal_exempts_lagging_ma_and_bias(caplog):
    """情境 2：平空轉多急漲 — 大週期翻多 + 收盤站上中軌 + 間隔 >=1 根 K 線，即使五線未齊且乖離 1.6x ATR 仍放行。"""
    caplog.set_level(logging.INFO)
    frame = _build_flip_frame(side="LONG", bias_atr=1.60, htf_trend="UPTREND")
    close_short_ts = int(frame.iloc[14]["timestamp"])
    account = SimpleNamespace(
        trades=[{"symbol": "龙虾/USDT", "action": "CLOSE_SHORT", "id": close_short_ts}]
    )
    ok, code, info = evaluate_closed_entry(
        frame,
        "LONG",
        price=float(frame.iloc[15]["close"]),
        account=account,
        symbol="龙虾/USDT",
        htf_trend="UPTREND",
    )
    assert ok is True
    assert code == "CLOSED_TREND_FLIP_BREAKOUT_LONG"
    assert info["trend_flip_exempt"] is True
    assert info["bias_reason"] == "TREND_FLIP_EXEMPT"
    assert any("TREND_FLIP_EXEMPT" in rec.message for rec in caplog.records)
    assert paper_entry_problem(
        frame, "LONG", quote=float(frame.iloc[15]["close"]),
        account=account, htf_trend="UPTREND",
    ) is None


def test_consolidation_without_htf_turn_remains_blocked():
    """情境 3：震盪盤整防亂開 — 大週期未轉向（FLAT）、五線糾纏且未突破中軌，維持阻擋。"""
    frame = _build_flip_frame(
        side="LONG",
        bias_atr=0.20,
        htf_trend="FLAT",
        tangled=True,
        last_bar_breakout=False,
    )
    ok, reason, _ = evaluate_closed_entry(
        frame,
        "LONG",
        price=float(frame.iloc[15]["close"]),
        symbol="龙虾/USDT",
        htf_trend="FLAT",
    )
    assert ok is False
    assert reason != "CLOSED_TREND_FLIP_BREAKOUT_LONG"


def test_same_bar_opposite_close_blocks_immediate_reversal():
    """情境 4：同根 K 線防雙殺 — 剛平多/平空的同一根 K 線內，阻擋立即反向開倉。"""
    frame = _build_flip_frame(side="SHORT", bias_atr=1.60, htf_trend="DOWNTREND")
    same_bar_ts = int(frame.iloc[15]["timestamp"]) + 15_000  # inside bar 15
    account = SimpleNamespace(
        trades=[{"symbol": "龙虾/USDT", "action": "CLOSE_LONG", "id": same_bar_ts}]
    )
    ok, reason, _ = evaluate_closed_entry(
        frame,
        "SHORT",
        price=float(frame.iloc[15]["close"]),
        account=account,
        symbol="龙虾/USDT",
        htf_trend="DOWNTREND",
    )
    assert ok is False
    assert reason == "BLOCKED_SAME_BAR_OPPOSITE_CLOSE"

    # Also verify LONG after same-bar CLOSE_SHORT
    long_frame = _build_flip_frame(side="LONG", bias_atr=1.60, htf_trend="UPTREND")
    same_bar_long_ts = int(long_frame.iloc[15]["timestamp"]) + 20_000
    long_account = SimpleNamespace(
        trades=[{"symbol": "龙虾/USDT", "action": "CLOSE_SHORT", "id": same_bar_long_ts}]
    )
    ok_long, reason_long, _ = evaluate_closed_entry(
        long_frame,
        "LONG",
        price=float(long_frame.iloc[15]["close"]),
        account=long_account,
        symbol="龙虾/USDT",
        htf_trend="UPTREND",
    )
    assert ok_long is False
    assert reason_long == "BLOCKED_SAME_BAR_OPPOSITE_CLOSE"


def test_ma15_bias_thresholds_normal_and_trend_flip_extreme(caplog):
    """驗證 MA15_BIAS 常態 1.80x ATR、轉折豁免放寬至 2.50x ATR 與日誌區分。"""
    caplog.set_level(logging.INFO)
    assert NORMAL_MA15_BIAS_MAX_ATR == 1.80
    assert TREND_FLIP_MA15_BIAS_MAX_ATR == 2.50

    # 常態 1.70x <= 1.80x 放行
    ok, reason, _ = evaluate_ma15_bias_protection(100.85, 100.0, 0.50, trend_flip_exempt=False, symbol="龙虾/USDT", side="LONG")
    assert ok is True and reason == "MA15_BIAS_OK"

    # 常態 1.90x > 1.80x 阻擋
    ok, reason, _ = evaluate_ma15_bias_protection(100.95, 100.0, 0.50, trend_flip_exempt=False, symbol="龙虾/USDT", side="LONG")
    assert ok is False and reason.startswith("BLOCKED_MA15_BIAS:")

    # 轉折豁免 2.20x <= 2.50x 放行並印 TREND_FLIP_EXEMPT
    ok, reason, _ = evaluate_ma15_bias_protection(101.10, 100.0, 0.50, trend_flip_exempt=True, symbol="龙虾/USDT", side="LONG")
    assert ok is True and reason == "TREND_FLIP_EXEMPT"

    # 轉折豁免極端插針 2.60x > 2.50x 阻擋
    ok, reason, _ = evaluate_ma15_bias_protection(101.30, 100.0, 0.50, trend_flip_exempt=True, symbol="龙虾/USDT", side="LONG")
    assert ok is False and reason.startswith("BLOCKED_MA15_BIAS_EXTREME:")


def test_ai_prompt_includes_bidirectional_trend_flip_rule():
    prompt = get_qwen_trading_engine_prompt()
    assert "不得因均線落後而輸出 `HOLD`" in prompt or "不得因均線落後而輸出 HOLD" in prompt
    assert "轉折破位豁免" in prompt


def test_htf_validator_passes_symbol_so_meme_kc_pos_above_midline_is_not_blocked():
    """回歸測試：龙虾/USDT 站上中軌 (KC_Pos ~ 0.70 > 0.35) 時，validate_htf_entry_trend 必須帶入 symbol 啟用放寬限制，不能被 VETO_MTF_MIDLINE_HOLD_LONG 擋死。"""
    from core.gates.htf_trend_lock import validate_htf_entry_trend

    frame = _build_flip_frame(side="LONG", bias_atr=0.80, htf_trend="UPTREND")
    # Place close at KC_Pos = 0.70 (strictly above middle=0.50, below upper=1.0)
    closed_idx = frame.index[-2]
    kc_mid = float(frame.at[closed_idx, "kc_middle"])
    kc_upper = float(frame.at[closed_idx, "kc_upper"])
    kc_lower = float(frame.at[closed_idx, "kc_lower"])
    target_close = kc_lower + 0.70 * (kc_upper - kc_lower)
    frame.at[closed_idx, "close"] = target_close
    frame.at[closed_idx, "open"] = kc_mid + 0.01
    frame.at[closed_idx, "high"] = target_close + 0.02
    frame.at[closed_idx, "low"] = kc_mid
    htf_rows = [
        {
            "timestamp": 1_700_000_000_000 + i * 300_000,
            "open": 100.0 + i * 0.2,
            "high": 100.3 + i * 0.2,
            "low": 99.9 + i * 0.2,
            "close": 100.2 + i * 0.2,
            "kc_upper": 101.0 + i * 0.2,
            "kc_middle": 100.0 + i * 0.2,
            "kc_lower": 99.0 + i * 0.2,
            "ma5": 100.15 + i * 0.2,
            "ma15": 99.95 + i * 0.15,
            "atr": 0.5,
            "is_closed": True,
        }
        for i in range(4)
    ]
    htf_df = pd.DataFrame(htf_rows)
    ok, reason, _ = validate_htf_entry_trend(
        frame, "LONG", frame_5m=htf_df, frame_15m=htf_df, symbol="龙虾/USDT",
    )
    assert ok is True, reason
    assert reason == "PERMIT_HTF_TREND_OR_TURN"

