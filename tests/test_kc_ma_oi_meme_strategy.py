"""Unit tests for Binance Futures Bot 2.0 Streamlined Meme Strategy."""

import pandas as pd
import pytest
from core.models.trading_types import IntentType, PositionSnapshot, Side
from core.strategies.kc_ma_oi_meme_strategy import KCMaOIStrategy, StrategyConfig


def _generate_synthetic_df(n: int = 50, trend: str = "UP") -> pd.DataFrame:
    rows = []
    base_price = 100.0
    for i in range(n):
        if i < n - 3:
            # Consolidation base around 100.0
            c = base_price + (i % 3) * 0.05
            o = c - 0.02
            h = c + 0.05
            l = c - 0.05
        else:
            # Fresh breakout right around KC midline (within 1-3 bars)
            step = (i - (n - 3)) * 0.12
            if trend == "UP":
                # Bar n-3 starts near base_price and breaks above
                o = base_price - 0.02 + step
                c = o + 0.10
                h = c + 0.02
                l = o - 0.02
            elif trend == "DOWN":
                # Bar n-3 starts near base_price and breaks below
                o = base_price + 0.02 - step
                c = o - 0.10
                h = o + 0.02
                l = c - 0.02
            else:
                c = base_price
                o = c
                h = c + 0.1
                l = c - 0.1
        rows.append({
            "timestamp": 1700000000000 + i * 60000,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": 1000.0,
        })
    return pd.DataFrame(rows)


def test_strategy_long_signal_on_streamlined_criteria():
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    # Positive KC trend + Price > kc_mid + MA5 up + Green bar
    intent = strategy.evaluate(
        symbol="龙虾/USDT",
        df=df,
        current_position=None,
        amount_usdt=25.0,
    )
    assert intent.intent_type == IntentType.OPEN_LONG
    assert intent.side == Side.LONG
    assert intent.amount_usdt == 25.0
    assert 0.0 < intent.suggested_sl_price < intent.price
    assert intent.suggested_tp_price > intent.price


def test_strategy_short_signal_on_streamlined_criteria():
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="DOWN")

    intent = strategy.evaluate(
        symbol="龙虾/USDT",
        df=df,
        current_position=None,
        amount_usdt=25.0,
    )
    assert intent.intent_type == IntentType.OPEN_SHORT
    assert intent.side == Side.SHORT
    assert intent.suggested_sl_price > intent.price
    assert intent.suggested_tp_price < intent.price


def test_calculate_indicators_ignores_nested_dataframe_attrs():
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50)
    expected = strategy.calculate_indicators(df)
    df.attrs["df_5m"] = _generate_synthetic_df(30, trend="UP")
    df.attrs["df_15m"] = _generate_synthetic_df(30, trend="DOWN")

    actual = strategy.calculate_indicators(df)

    for column in expected.columns:
        assert actual[column].equals(expected[column])


def test_strategy_not_blocked_by_extreme_funding_or_oi():
    """Verify that OI plunges and extreme funding rates do NOT block entry anymore."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    intent = strategy.evaluate(
        symbol="龙虾/USDT",
        df=df,
        current_position=None,
        oi_change_rate=-0.10,
        funding_rate=0.0015,
    )
    assert intent.intent_type == IntentType.OPEN_LONG
    assert intent.side == Side.LONG


def test_strategy_hard_gate_requires_green_candle_for_long():
    """Verify that Long entry is strictly rejected if current candle is red (price < open)."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    last_idx = df.index[-1]
    df.loc[last_idx, "open"] = 100.50
    df.loc[last_idx, "close"] = 100.30  # Red bar

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_hard_gate_requires_red_candle_for_short():
    """Verify that Short entry is strictly rejected if current candle is green (price > open)."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="DOWN")

    last_idx = df.index[-1]
    df.loc[last_idx, "open"] = 99.50
    df.loc[last_idx, "close"] = 99.70  # Green bar

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_veto_on_reversal_wick_60pct():
    """Verify that an upper wick > 60% of candle body vetoes Long entry."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    last_idx = df.index[-1]
    df.loc[last_idx, "open"] = 100.20
    df.loc[last_idx, "close"] = 100.30  # body = 0.10
    df.loc[last_idx, "high"] = 100.40   # upper wick = 0.10 > 0.06 (60% of body)
    df.loc[last_idx, "low"] = 100.18

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_veto_on_extreme_bias_3_0_atr():
    """Verify that price bias from MA15 exceeding 3.0 ATR strictly vetoes entry."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    df = strategy.calculate_indicators(df)

    last_idx = df.index[-1]
    ma15 = float(df.loc[last_idx, "ma15"])
    atr = float(df.loc[last_idx, "atr"])
    # Force price to be 3.5 ATR above MA15
    df.loc[last_idx, "close"] = ma15 + 3.5 * atr
    df.loc[last_idx, "open"] = df.loc[last_idx, "close"] - 0.1
    df.loc[last_idx, "high"] = df.loc[last_idx, "close"] + 0.02
    df.loc[last_idx, "low"] = df.loc[last_idx, "open"] - 0.02

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_holding_resilient_to_pullback():
    """Verify that during a trend, normal pullbacks do NOT trigger premature exit."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        margin=20.0,
        bars_held=5,  # Within the 10-bar initial protection period
    )

    # Price has a mild pullback bar, but KC slope is still positive
    last_idx = df.index[-1]
    df.loc[last_idx, "open"] = 100.30
    df.loc[last_idx, "close"] = 100.28
    df.loc[last_idx, "high"] = 100.35
    df.loc[last_idx, "low"] = 100.25

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=pos)
    assert intent.intent_type == IntentType.NONE
    assert intent.reason == "HOLD_LONG_INITIAL_PROTECTION"


def test_strategy_exit_on_kc_slope_reversal_after_protection():
    """Verify that when KC midline slope actually reverses downward after protection period, long exits."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="DOWN")

    # Make the last candle a red candle closing below open
    last_idx = df.index[-1]
    df.loc[last_idx, "open"] = 99.82
    df.loc[last_idx, "close"] = 99.80
    df.loc[last_idx, "high"] = 99.85
    df.loc[last_idx, "low"] = 99.78

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=99.80,
        qty=10.0,
        margin=20.0,
        bars_held=15,  # Exceeded the 10-bar protection period
    )

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=pos)
    assert intent.intent_type == IntentType.CLOSE_ALL
    assert (
        "KC中軌斜率實質反轉" in intent.reason
        or "連續2根反向實體" in intent.reason
        or "趨勢正式反轉" in intent.reason
        or "連續2根實體" in intent.reason
    )


def test_strategy_exit_on_bearish_engulf_breaking_ma5():
    """Verify that a large bearish engulfing bar breaking MA5 triggers full exit when profit is expanded and KC broken."""
    strategy = KCMaOIStrategy()
    rows = []
    base_price = 100.0
    for i in range(50):
        c = base_price + i * 0.05
        rows.append({"timestamp": 1700000000000 + i * 60000, "open": c - 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0})
    df = pd.DataFrame(rows)

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=99.0,  # 顯著獲利 (ROE > 10%)
        highest_roe=18.0,
        qty=10.0,
        margin=20.0,
        bars_held=12,
        extra={"touched_kc_outer": True, "peak_gain_atr": 2.5},
    )

    last_idx = df.index[-1]
    prev_idx = df.index[-2]

    df.loc[prev_idx, "open"] = 102.35
    df.loc[prev_idx, "close"] = 102.45
    df.loc[last_idx, "open"] = 102.48
    df.loc[last_idx, "close"] = 102.34
    df.loc[last_idx, "high"] = 102.50
    df.loc[last_idx, "low"] = 102.30

    calc_df = strategy.calculate_indicators(df)
    calc_df.loc[last_idx, "kc_middle"] = 102.40  # 模擬跌破中軌且中軌下拐
    calc_df.loc[last_idx, "kc_middle_slope"] = -0.01
    strategy.calculate_indicators = lambda d: calc_df

    intent = strategy.evaluate(symbol="龙虾/USDT", df=calc_df, current_position=pos)
    assert intent.intent_type == IntentType.CLOSE_ALL
    assert intent.close_ratio == 1.0
    assert (
        "波段力竭反轉平倉" in intent.reason
        or "破位平多" in intent.reason
        or "實質反轉向下" in intent.reason
        or "鎖利" in intent.reason
    )


def test_strategy_holds_full_position_at_outer_rail():
    """Verify that hitting the 2.5 ATR outer rail does NOT partially close 50%, but holds full position."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    df = strategy.calculate_indicators(df)

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        margin=20.0,
        bars_held=3,
    )

    curr_kc_outer = float(df.iloc[-1]["kc_upper_outer"])
    df.loc[df.index[-1], "close"] = curr_kc_outer + 0.1

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=pos)
    # Rule 1: Deleted 2.5 ATR 50% partial exit! It must HOLD to eat the full wave!
    assert intent.intent_type == IntentType.NONE
    assert intent.reason.startswith("HOLD_LONG")


def test_strategy_blocked_by_weak_candle_body():
    """Verify that a breakout candle with body < 0.35 ATR is blocked (Filter 1: anti-chop small steps)."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    df = strategy.calculate_indicators(df)
    last_idx = df.index[-1]
    atr = float(df.loc[last_idx, "atr"])
    # Set candle body to very small (0.10 * ATR < 0.35 * ATR)
    df.loc[last_idx, "open"] = 100.30
    df.loc[last_idx, "close"] = 100.30 + 0.10 * atr
    df.loc[last_idx, "high"] = df.loc[last_idx, "close"] + 0.01
    df.loc[last_idx, "low"] = df.loc[last_idx, "open"] - 0.01

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_blocked_by_insufficient_kc_separation():
    """Verify that a breakout candle too close to KC middle (< 0.12 ATR) is blocked (Filter 1)."""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    df = strategy.calculate_indicators(df)
    last_idx = df.index[-1]
    kc_mid = float(df.loc[last_idx, "kc_middle"])
    atr = float(df.loc[last_idx, "atr"])
    # Price is above KC middle, but only by 0.05 ATR (< 0.12 ATR)
    df.loc[last_idx, "close"] = kc_mid + 0.05 * atr
    df.loc[last_idx, "open"] = kc_mid - 0.40 * atr  # Large body, but close is too close to KC middle
    df.loc[last_idx, "high"] = df.loc[last_idx, "close"] + 0.01
    df.loc[last_idx, "low"] = df.loc[last_idx, "open"] - 0.01

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE


def test_strategy_blocked_by_ma_tangle_not_diverging():
    """Verify that entry is blocked if MA5 and MA15 gap is shrinking (Filter 2: anti-chop tangle)."""
    strategy = KCMaOIStrategy(StrategyConfig(require_ma_diverging=True))
    # Create custom df where close prices cause MA5/MA15 gap to shrink
    df = _generate_synthetic_df(50, trend="UP")
    # Tweak last two rows to make MA gap shrink
    last_idx = df.index[-1]
    prev_idx = df.index[-2]

    # Calculate indicators first
    df = strategy.calculate_indicators(df)

    # Now pass df with manual columns or let calculate_indicators run, but override:
    # Instead of overriding after calculate_indicators inside test, evaluate calls calculate_indicators.
    # So we shape the close prices:
    # If close prices stall or pullback slightly, MA5 starts decelerating while MA15 still rises -> gap shrinks
    # To test pure gap check cleanly, pass StrategyInput:
    curr_row = df.iloc[-1]
    prev_row = df.iloc[-2]
    from core.strategies.kc_ma_oi_meme_strategy import StrategyInput
    inp = StrategyInput(
        symbol="龙虾/USDT",
        df=df,
        close=float(curr_row["close"]),
        high=float(curr_row["high"]),
        low=float(curr_row["low"]),
        open=float(curr_row["open"]),
        ema20=float(curr_row["kc_middle"]),
        atr=float(curr_row["atr"]),
        ma5=100.90,
        ma15=100.80,       # curr gap = 0.10
        prev_ma5=100.80,
        prev_ma15=100.30,  # prev gap = 0.50 -> curr gap (0.10) < prev gap (0.50) => tangled!
    )
    # When evaluate() is called with StrategyInput, df is re-calculated by calculate_indicators(df).
    # To test strategy's evaluate logic with exact ma values, we can patch df's close or mock calculate_indicators:
    strategy.calculate_indicators = lambda d: d
    df.loc[prev_idx, "ma5"] = 100.80
    df.loc[prev_idx, "ma15"] = 100.30
    df.loc[last_idx, "ma5"] = 100.90
    df.loc[last_idx, "ma15"] = 100.80

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.NONE



def test_wave_end_vetoed_when_kc_midline_holds_or_unexpanded():
    """Verify that WAVE_END is strictly vetoed (VETO_HOLD) when KC midline holds or profit not yet expanded."""
    strategy = KCMaOIStrategy()
    rows = []
    base_price = 100.0
    for i in range(50):
        c = base_price + i * 0.05
        rows.append({"timestamp": 1700000000000 + i * 60000, "open": c - 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0})
    df = pd.DataFrame(rows)

    # 1. 測試情境 A：多單持倉，初期階段尚未啟動鎖利，雖然出現反向陰線包陽，但 KC 中軌向上且價格在 KC 中軌之上 -> 強制續抱！
    pos_holding = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=102.10,
        qty=10.0,
        margin=20.0,
        bars_held=12,
        extra={"touched_kc_outer": True},
    )
    last_idx = df.index[-1]
    prev_idx = df.index[-2]
    df.loc[prev_idx, "open"] = 102.35
    df.loc[prev_idx, "close"] = 102.45
    df.loc[last_idx, "open"] = 102.48
    df.loc[last_idx, "close"] = 102.15
    df.loc[last_idx, "high"] = 102.50
    df.loc[last_idx, "low"] = 102.10

    intent_a = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=pos_holding)
    assert intent_a.intent_type == IntentType.NONE
    assert "HOLD_LONG" in intent_a.reason

    # 2. 測試情境 B：空單持倉，雖然出現反向陽線包陰，但 KC 中軌向下且價格在 KC 中軌之下 -> 強制續抱！
    rows_down = []
    base_down = 100.0
    for i in range(50):
        c = base_down - i * 0.05
        rows_down.append({"timestamp": 1700000000000 + i * 60000, "open": c + 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0})
    df_down = pd.DataFrame(rows_down)
    pos_short = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.SHORT,
        entry_price=97.90,
        qty=10.0,
        margin=20.0,
        bars_held=12,
        extra={"touched_kc_outer": True},
    )
    last_idx_d = df_down.index[-1]
    prev_idx_d = df_down.index[-2]
    df_down.loc[prev_idx_d, "open"] = 97.65
    df_down.loc[prev_idx_d, "close"] = 97.55
    df_down.loc[last_idx_d, "open"] = 97.52
    df_down.loc[last_idx_d, "close"] = 97.85
    df_down.loc[last_idx_d, "high"] = 97.90
    df_down.loc[last_idx_d, "low"] = 97.50

    intent_b = strategy.evaluate(symbol="龙虾/USDT", df=df_down, current_position=pos_short)
    assert intent_b.intent_type == IntentType.NONE
    assert "HOLD_SHORT" in intent_b.reason


def test_profit_lock_active_bypasses_kc_middle_holding_and_locks_profit_on_drop():
    """驗證：一旦啟動鎖利 (Profit Lock Active)，保護利潤為最高優先級，不再受守穩 KC 中軌阻攔！
    當盤中即時價格跌破動態移動保底線且為陰線時，立即平多鎖利！"""
    strategy = KCMaOIStrategy()
    rows = []
    base_price = 100.0
    for i in range(50):
        c = base_price + i * 0.05
        rows.append({"timestamp": 1700000000000 + i * 60000, "open": c - 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0})
    df = pd.DataFrame(rows)

    # 模擬持倉：進場價 100.0，波段最高衝到 103.0 (浮盈 3.0，ROE 60%)，已處於 Profit Lock Active 狀態
    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        margin=20.0,
        highest_roe=60.0,
        bars_held=15,
        extra={"profit_lock_active": True, "highest_price": 103.0, "peak_gain_atr": 3.5},
    )
    last_idx = df.index[-1]
    # 當前 K 棒為陰線，價格跌至 101.50 (跌破 70% 鎖利線 102.10)，但中軌在 101.20 且斜率向上
    df.loc[last_idx, "open"] = 102.00
    df.loc[last_idx, "close"] = 101.50
    df.loc[last_idx, "high"] = 102.10
    df.loc[last_idx, "low"] = 101.40

    calc_df = strategy.calculate_indicators(df)
    calc_df.loc[last_idx, "kc_middle"] = 101.20  # 價格 101.50 仍在 KC 中軌 101.20 之上
    calc_df.loc[last_idx, "kc_middle_slope"] = 0.02  # 中軌持續向上
    strategy.calculate_indicators = lambda d: calc_df

    intent = strategy.evaluate(symbol="龙虾/USDT", df=calc_df, current_position=pos)
    # 必須成功平多鎖利，絕對不受「價格在 KC 中軌之上」攔截！
    assert intent.intent_type == IntentType.CLOSE_ALL
    assert "鎖利" in intent.reason


def test_physical_candle_guard_vetoes_exit_on_counter_candle():
    """驗證：平倉物理 K 線方向防呆硬閘門。
    當前即時 K 線翻為陽線 (綠 K) 時，一票否決平多 (VETO_EXIT)！"""
    strategy = KCMaOIStrategy()
    rows = []
    base_price = 100.0
    for i in range(50):
        c = base_price + i * 0.05
        rows.append({"timestamp": 1700000000000 + i * 60000, "open": c - 0.02, "high": c + 0.03, "low": c - 0.03, "close": c, "volume": 1000.0})
    df = pd.DataFrame(rows)

    pos = PositionSnapshot(
        symbol="龙虾/USDT",
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        margin=20.0,
        highest_roe=50.0,
        bars_held=15,
        extra={"profit_lock_active": True, "highest_price": 103.0},
    )
    last_idx = df.index[-1]
    # 當前 K 棒為陽線 (買盤拉升中：open=101.50, close=101.80 > open)
    df.loc[last_idx, "open"] = 101.50
    df.loc[last_idx, "close"] = 101.80
    df.loc[last_idx, "high"] = 101.90
    df.loc[last_idx, "low"] = 101.40

    calc_df = strategy.calculate_indicators(df)
    calc_df.loc[last_idx, "kc_middle"] = 101.20
    calc_df.loc[last_idx, "kc_middle_slope"] = 0.02
    strategy.calculate_indicators = lambda d: calc_df

    intent = strategy.evaluate(symbol="龙虾/USDT", df=calc_df, current_position=pos)
    # 陽線時買盤反攻，物理防呆閘門一票否決平多！
    assert intent.intent_type == IntentType.NONE


def test_strategy_entry_blocked_by_narrow_ma_spread():
    """驗證【防橫盤條件2】：MA5 與 MA15 發散間距小於 0.15 * ATR (水平麻花捲) 時，嚴禁開倉！"""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    calc_df = strategy.calculate_indicators(df)
    last_idx = calc_df.index[-1]
    atr = float(calc_df.loc[last_idx, "atr"])
    # 刻意將 MA5 與 MA15 設得極度黏著 (間距只有 0.05 * ATR < 0.15 * ATR)
    calc_df.loc[last_idx, "ma5"] = calc_df.loc[last_idx, "kc_middle"] + 0.05 * atr
    calc_df.loc[last_idx, "ma15"] = calc_df.loc[last_idx, "kc_middle"]
    strategy.calculate_indicators = lambda d: calc_df

    intent = strategy.evaluate(symbol="龙虾/USDT", df=calc_df, current_position=None)
    assert intent.intent_type == IntentType.NONE
    assert intent.reason == "NO_SETUP"
    assert intent.indicators.get("ma_spread_ok") is False


def test_strategy_entry_blocked_inside_box():
    """驗證【防橫盤條件3】：開多時未突破過去 6 根收盤棒最高價 (被壓在箱體內部) 時，嚴禁開倉！"""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")
    # 將過去第 -4 根的 high 故意設得非常高 (例如 105.0)，模擬上方有箱體壓力未突破
    df.loc[df.index[-4], "high"] = 105.0

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    # 當前價格約 100.32 < 105.0，未突破過去 6 根最高價箱體，嚴禁開多！
    assert intent.intent_type == IntentType.NONE
    assert intent.reason == "NO_SETUP"
    assert intent.indicators.get("box_breakout_long") is False


def test_strategy_entry_allowed_when_all_three_consolidation_guards_pass():
    """驗證：當 1. 實體動能 >= 0.35 ATR 2. MA5/15 發散 >= 0.15 ATR 且擴大 3. 突破過去 6 根箱體
    全部滿足時，順利授權開多！"""
    strategy = KCMaOIStrategy()
    df = _generate_synthetic_df(50, trend="UP")

    intent = strategy.evaluate(symbol="龙虾/USDT", df=df, current_position=None)
    assert intent.intent_type == IntentType.OPEN_LONG
    assert intent.indicators.get("body_ok_long") is True
    assert intent.indicators.get("ma_spread_ok") is True
    assert intent.indicators.get("box_breakout_long") is True
