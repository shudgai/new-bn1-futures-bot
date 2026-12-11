import asyncio

import pandas as pd
import pytest

from core.services.post_exit_reentry_guard import (
    POST_EXIT_STATE_KEY,
    lobster_auto_entry_reentry_problem,
    record_lobster_reentry_fill,
    same_1m_exit_lock_problem,
)


_EXIT_MS = 1_800_000_000_000


class _Account:
    def __init__(self):
        self.entry_filter_last = {
            POST_EXIT_STATE_KEY: {
                "龙虾/USDT": {
                    "version": 1,
                    "last_exit_1m_open_time": _EXIT_MS,
                    "exit_timestamp_ms": _EXIT_MS + 20_000,
                    "closed_side": "LONG",
                    "exit_reason": "EXIT_BY_LOBSTER_INTRABAR_2ATR_SPIKE",
                    "cooldown_required": True,
                    "cooldown_count": 0,
                    "wave_direction": "UP",
                    "wave_id": 0,
                    "re_entry_count_in_wave": 2,
                },
            },
        }
        self._channel_exit_frames = {}
        self._macro_trend_frame_5m = {}


def _frames():
    rows_1m = []
    for index in range(4):
        stamp = _EXIT_MS - 2 * 60_000 + index * 60_000
        rows_1m.append({
            "timestamp": stamp,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "kc_middle": 100.0 + index * 0.1,
            "is_closed": True,
        })
    frame_1m = pd.DataFrame(rows_1m)
    frame_1m.attrs["timeframe_ms"] = 60_000

    rows_5m = []
    for index in range(10):
        stamp = _EXIT_MS + index * 300_000
        close = 100.0 + index
        rows_5m.append({
            "timestamp": stamp,
            "open": close - 0.2,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "is_closed": True,
        })
    frame_5m = pd.DataFrame(rows_5m)
    frame_5m.attrs["timeframe_ms"] = 300_000
    return frame_1m, frame_5m


def test_same_exit_minute_lock_blocks_every_authority():
    account = _Account()

    problem = same_1m_exit_lock_problem(
        account, "龙虾/USDT", now_ms=_EXIT_MS + 59_999,
    )

    assert problem == "BLOCKED_SAME_1M_BAR_POST_EXIT"


def test_wait_is_exempt_from_auto_cooldown_and_wave_limit(monkeypatch):
    monkeypatch.setattr("core.config.PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    account = _Account()
    frame_1m, frame_5m = _frames()

    problem = lobster_auto_entry_reentry_problem(
        account,
        "龙虾/USDT",
        "LONG",
        frame_1m,
        frame_5m,
        entry_authority="WAIT",
        now_ms=_EXIT_MS + 120_000,
    )

    assert problem is None


@pytest.mark.parametrize(
    ("side", "expected"),
    [
        ("LONG", "BLOCKED_LOBSTER_1M_KC_REENTRY_COOLDOWN_1_OF_2"),
        ("SHORT", None),
    ],
)
def test_cooldown_only_blocks_the_closed_direction(side, expected, monkeypatch):
    monkeypatch.setattr("core.config.PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    account = _Account()
    frame_1m, frame_5m = _frames()
    state = account.entry_filter_last[POST_EXIT_STATE_KEY]["龙虾/USDT"]
    state["re_entry_count_in_wave"] = 0

    problem = lobster_auto_entry_reentry_problem(
        account,
        "龙虾/USDT",
        side,
        frame_1m,
        frame_5m,
        now_ms=_EXIT_MS + 300_000,
    )

    assert problem == expected


def test_successful_auto_reentry_increments_but_wait_fill_does_not(monkeypatch):
    monkeypatch.setattr("core.config.PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    account = _Account()
    frame_1m, frame_5m = _frames()
    state = account.entry_filter_last[POST_EXIT_STATE_KEY]["龙虾/USDT"]
    state.update(cooldown_required=False, re_entry_count_in_wave=0)
    entry_context = {"frame": frame_1m, "frame_5m": frame_5m}

    record_lobster_reentry_fill(
        account, "龙虾/USDT", "LONG",
        {**entry_context, "entry_authority": "WAIT"},
    )
    assert state["re_entry_count_in_wave"] == 0

    record_lobster_reentry_fill(
        account, "龙虾/USDT", "LONG",
        {**entry_context, "entry_authority": "AUTO"},
    )
    assert state["re_entry_count_in_wave"] == 1


def test_wait_firewall_applies_only_the_same_bar_lock(monkeypatch):
    from core.services.entry_firewall import validate_account_entry

    monkeypatch.setattr("core.config.PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    account = _Account()
    account.positions = {}
    account.closing_lock = set()
    account.pending_limit_orders = {}
    account.entry_filter_last[POST_EXIT_STATE_KEY]["龙虾/USDT"][
        "cooldown_required"
    ] = True
    account.entry_filter_last[POST_EXIT_STATE_KEY]["龙虾/USDT"][
        "re_entry_count_in_wave"
    ] = 2

    blocked_context = {
        "source": "NORMAL",
        "entry_authority": "WAIT",
        "quote_timestamp": _EXIT_MS + 30_000,
        "entry_gate_quote": 100.0,
    }
    with pytest.raises(ValueError, match="BLOCKED_SAME_1M_BAR_POST_EXIT"):
        asyncio.run(validate_account_entry(
            account, "龙虾/USDT", "LONG", blocked_context,
        ))

    passed_context = {
        **blocked_context,
        "quote_timestamp": _EXIT_MS + 60_001,
    }
    result = asyncio.run(validate_account_entry(
        account, "龙虾/USDT", "LONG", passed_context,
    ))
    assert result["type"] == "DIRECT_ACCOUNT_SIMULATION"


def test_automatic_firewall_enforces_same_direction_cooldown_before_submit(monkeypatch):
    from core.services.entry_firewall import validate_account_entry

    monkeypatch.setattr("core.config.PORT", 8006)
    monkeypatch.delenv("LOBSTER_5M_POLICY_ENABLED", raising=False)
    account = _Account()
    account.positions = {}
    account.closing_lock = set()
    account.pending_limit_orders = {}
    frame_1m, frame_5m = _frames()
    context = {
        "source": "NORMAL",
        "frame": frame_1m,
        "frame_5m": frame_5m,
        "quote_timestamp": _EXIT_MS + 300_000,
        "entry_gate_quote": 100.0,
    }

    with pytest.raises(
        ValueError,
        match="BLOCKED_LOBSTER_1M_KC_REENTRY_COOLDOWN_1_OF_2",
    ):
        asyncio.run(validate_account_entry(
            account, "龙虾/USDT", "LONG", context,
        ))
