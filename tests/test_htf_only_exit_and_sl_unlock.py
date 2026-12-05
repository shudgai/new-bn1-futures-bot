import asyncio
import time
from types import SimpleNamespace

import pandas as pd

from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import PositionStateMachine, PositionStatus, Side
from core.paper_account import PaperAccount
from core.services.exits.htf_only_exit import (
    POSITION_EXIT_POLICY_CONFIG,
    evaluate_htf_only_ordinary_exit,
    evaluate_sl_lock_unlock,
)


def _snap(*, mid_dir: int, ma5_dir: int, ma15_dir: int, close_vs_mid: int, atr: float = 0.2):
    mid = 100.0 + mid_dir * 0.2
    prev_mid = 100.0
    ma5 = 100.0 + ma5_dir * 0.2
    prev_ma5 = 100.0
    ma15 = 100.0 + ma15_dir * 0.1
    prev_ma15 = 100.0
    close = mid + close_vs_mid * 0.3
    return {
        "mid": mid, "prev_mid": prev_mid,
        "ma5": ma5, "prev_ma5": prev_ma5,
        "ma15": ma15, "prev_ma15": prev_ma15,
        "upper": mid + 1.0, "prev_upper": prev_mid + 1.0,
        "lower": mid - 1.0, "prev_lower": prev_mid - 1.0,
        "close": close, "prev_close": 100.0, "open": 100.0,
        "atr": atr,
    }


def _make_1m_df():
    now_min = (int(time.time()) // 60) * 60
    rows = [
        {
            "timestamp": (now_min - (29 - i) * 60) * 1000,
            "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
            "ma3": 100.0, "ma5": 100.0, "ma15": 100.0,
            "kc_middle": 100.0, "kc_upper": 101.0, "kc_lower": 99.0,
            "atr": 0.2, "is_closed": i < 29,
        }
        for i in range(30)
    ]
    df = pd.DataFrame(rows)
    df.attrs["timeframe_ms"] = 60_000
    return df


def test_policy_config_reflects_htf_only_requirements():
    assert POSITION_EXIT_POLICY_CONFIG["policy"] == "HTF_REVERSAL_OR_NET_ROE_PROFIT_LOCK"
    assert POSITION_EXIT_POLICY_CONFIG["ordinary_kc_reversal"] == "5M_AND_15M_CLOSED_KC_MID_MA5_MA15_REVERSAL"
    assert POSITION_EXIT_POLICY_CONFIG["exit_decision_timeframe"] == "5M,15M"
    assert POSITION_EXIT_POLICY_CONFIG["exit_confirmation"] == "COMPLETED_CANDLES_ONLY"
    assert POSITION_EXIT_POLICY_CONFIG["ordinary_exit_1m_enabled"] is False
    assert POSITION_EXIT_POLICY_CONFIG["meme_holding_timeframe"] == "5M"
    assert POSITION_EXIT_POLICY_CONFIG["min_completed_held_bars_timeframe"] == "5M"
    assert POSITION_EXIT_POLICY_CONFIG["htf_lock"] == "FAIL_CLOSED_ON_MISSING_DATA"


def test_6_1_1m_signals_never_trigger_ordinary_exit_while_htf_aligned():
    df = _make_1m_df()
    # 1M shows bearish cross/reversal, but 5M & 15M still UPTREND
    df.attrs["htf_trend_summary"] = {
        "5m": _snap(mid_dir=1, ma5_dir=1, ma15_dir=1, close_vs_mid=1),
        "15m": _snap(mid_dir=1, ma5_dir=1, ma15_dir=1, close_vs_mid=1),
    }
    ok_long, reason_long, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df)
    assert ok_long is False
    assert reason_long == "HTF_EXIT_BLOCKED_15M_STILL_SUPPORTS_TREND"

    # SHORT held while 5M & 15M still DOWNTREND
    df.attrs["htf_trend_summary"] = {
        "5m": _snap(mid_dir=-1, ma5_dir=-1, ma15_dir=-1, close_vs_mid=-1),
        "15m": _snap(mid_dir=-1, ma5_dir=-1, ma15_dir=-1, close_vs_mid=-1),
    }
    ok_short, reason_short, _ = evaluate_htf_only_ordinary_exit({"side": "SHORT"}, df)
    assert ok_short is False
    assert reason_short == "HTF_EXIT_BLOCKED_15M_STILL_SUPPORTS_TREND"


def test_6_2_htf_exit_confirmation_and_fail_closed_cases():
    df = _make_1m_df()

    # 1. 5M reversed, but 15M still strictly UPTREND -> hold
    df.attrs["htf_trend_summary"] = {
        "5m": _snap(mid_dir=-1, ma5_dir=-1, ma15_dir=-1, close_vs_mid=-1),
        "15m": _snap(mid_dir=1, ma5_dir=1, ma15_dir=1, close_vs_mid=1),
    }
    ok1, r1, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df)
    assert ok1 is False and r1 == "HTF_EXIT_BLOCKED_15M_STILL_SUPPORTS_TREND"

    # 2. 5M closed reversal & 15M no longer supports LONG -> allow exit
    df.attrs["htf_trend_summary"] = {
        "5m": _snap(mid_dir=-1, ma5_dir=-1, ma15_dir=-1, close_vs_mid=-1),
        "15m": _snap(mid_dir=0, ma5_dir=-1, ma15_dir=1, close_vs_mid=-1),
    }
    ok2, r2, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df)
    assert ok2 is True and r2 == "EXIT_BY_HTF_5M_15M_STRUCTURE_REVERSAL"

    # 3. Unclosed HTF candle -> Fail-Closed
    df.attrs["htf_unclosed"] = True
    ok3, r3, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df)
    assert ok3 is False and r3 == "HTF_EXIT_BLOCKED_UNCLOSED_CANDLE"
    df.attrs.pop("htf_unclosed", None)

    # 4. Stale HTF data -> Fail-Closed
    now_ms = int(time.time() * 1000)
    df.attrs["htf_snapshot_ms"] = now_ms - 2_000_000
    ok4, r4, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df, now_ms=now_ms)
    assert ok4 is False and r4 == "HTF_DATA_STALE"
    df.attrs.pop("htf_snapshot_ms", None)

    # 5. Missing HTF data -> Fail-Closed
    df.attrs["htf_trend_summary"] = {"5m": None, "15m": None}
    ok5, r5, _ = evaluate_htf_only_ordinary_exit({"side": "LONG"}, df)
    assert ok5 is False and r5 == "HTF_DATA_INVALID"


def test_6_4_last_exit_sl_lock_finite_unlock_and_persistence(tmp_path):
    df = _make_1m_df()
    df.attrs["htf_trend_summary"] = {
        "5m": _snap(mid_dir=1, ma5_dir=1, ma15_dir=1, close_vs_mid=1),
        "15m": _snap(mid_dir=1, ma5_dir=1, ma15_dir=1, close_vs_mid=1),
    }

    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    now_sec = time.time()
    sm.last_exit_reason = "STOP_LOSS"
    sm.last_close_ts = now_sec - 60.0  # only 60s elapsed (< 300s cooldown)

    # 1. Cooldown not finished -> stays locked
    ok1, r1 = evaluate_sl_lock_unlock(sm, df, now_ms=int(now_sec * 1000))
    assert ok1 is False and r1 == "LAST_EXIT_SL_LOCK_COOLDOWN_ACTIVE"

    # 2. Cooldown finished, but HTF missing -> Fail-Closed stays locked
    sm.last_close_ts = now_sec - 360.0
    df_missing = _make_1m_df()
    ok2, r2 = evaluate_sl_lock_unlock(sm, df_missing, now_ms=int(now_sec * 1000))
    assert ok2 is False and r2 == "LAST_EXIT_SL_LOCK_HTF_DATA_MISSING"

    # 3. Cooldown finished + 5M bar completed + valid HTF trend -> unlocks & persists
    sm_path = str(tmp_path / "sm.json")
    sm._state_filepath = sm_path
    ok3, r3 = evaluate_sl_lock_unlock(sm, df, now_ms=int(now_sec * 1000), persist=True)
    assert ok3 is True and r3 == "SL_LOCK_UNLOCKED_HTF_CONFIRMED"
    assert sm.last_exit_reason == ""

    restored = PositionStateMachine.load_from_file(sm_path, symbol="龙虾/USDT")
    assert restored is not None and restored.last_exit_reason == ""
