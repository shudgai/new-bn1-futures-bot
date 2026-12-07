import json

import pandas as pd
import pytest

from core.gates.holding_protection_gate import is_safety_exit_reason
from core.gates.true_pivot_gate import is_urgent_safety_exit_reason
from core.models.trading_types import PositionStateMachine, Side
from core.services import order_audit_trail, post_exit_reentry_guard
from core.services import candle_data
from core.services.exits.turbo_peak_trailing import (
    STATE_KEY,
    TURBO_TRAIL_REASON,
    update_turbo_peak_trailing,
)
from core.services.exits.authorized_position_exit import automated_position_exit_allowed
from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason


def _position(side="LONG", entry=0.00818, uid="position-a"):
    return {
        "symbol": "LOBSTER/USDT",
        "side": side,
        "entry_price": entry,
        "qty": 1.0,
        "position_uid": uid,
        "extra": {
            "position_uid": uid,
            STATE_KEY: {
                "position_uid": uid,
                "peak_price": entry,
                "trailing_armed": False,
            },
        },
    }


def test_slow_move_does_not_arm_turbo_exit_and_keeps_trend_lane_untouched():
    position = _position()

    decision = update_turbo_peak_trailing(position, 0.00830)

    assert decision is None
    assert position["extra"][STATE_KEY]["peak_price"] == pytest.approx(0.00830)
    assert position["extra"][STATE_KEY]["trailing_armed"] is False


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_surge_arms_then_intrabar_half_percent_callback_triggers(side):
    entry = 0.00818
    peak = 0.00839 if side == "LONG" else 0.00818 / 1.0256
    position = _position(side, entry)
    first = update_turbo_peak_trailing(position, peak)
    exit_quote = peak * (1.0 - 0.0051 if side == "LONG" else 1.0 + 0.0051)
    decision = update_turbo_peak_trailing(position, exit_quote)

    assert first is None
    assert decision is not None
    assert decision["reason"] == TURBO_TRAIL_REASON
    assert decision["trailing_armed"] is True
    assert decision["drawdown_pct"] >= 0.5
    assert decision["entry_price"] == pytest.approx(entry)
    assert decision["peak_price"] == pytest.approx(peak)
    assert decision["exit_price"] == pytest.approx(exit_quote)


def test_live_one_minute_extreme_updates_peak_before_quote_callback():
    position = _position()
    frame = pd.DataFrame([{
        "is_closed": False,
        "high": 0.00839,
        "low": 0.00818,
    }])

    update_turbo_peak_trailing(position, 0.00838, frame=frame)
    decision = update_turbo_peak_trailing(position, 0.008348, frame=frame)

    assert decision is not None
    assert decision["peak_price"] == pytest.approx(0.00839)
    assert decision["drawdown_pct"] >= 0.5


def test_new_position_uid_resets_peak_state_and_close_clears_state():
    position = _position()
    update_turbo_peak_trailing(position, 0.00839)
    position["position_uid"] = "position-b"
    position["extra"]["position_uid"] = "position-b"
    position["entry_price"] = 0.00850

    assert update_turbo_peak_trailing(position, 0.00851) is None
    assert position["extra"][STATE_KEY] == {
        "position_uid": "position-b",
        "peak_price": pytest.approx(0.00851),
        "trailing_armed": False,
    }

    state_machine = PositionStateMachine("LOBSTER/USDT")
    opened = state_machine.on_entry(
        side=Side.LONG, entry_price=100.0, qty=1.0,
        timestamp_ms=1_700_000_000_000,
        extra={"position_uid": "uid-reset", "position_id": "uid-reset"},
    )
    assert opened.extra[STATE_KEY]["trailing_armed"] is False
    state_machine.on_close_completed(1.0, reason=TURBO_TRAIL_REASON, exit_price=100.5)
    assert STATE_KEY not in opened.extra


def test_turbo_exit_remains_a_profit_lock_with_existing_reentry_cooldown(monkeypatch):
    stamp = 1_700_000_000_000
    frame = pd.DataFrame([{"timestamp": stamp + 60_000, "is_closed": True}])
    frame.attrs["timeframe_ms"] = 60_000
    monkeypatch.setattr(
        candle_data,
        "closed_entry_candles",
        lambda _frame: frame,
    )
    account = type("Account", (), {
        "trades": [],
        "last_closed_trades": {
            "LOBSTER/USDT": {
                "timestamp_ms": stamp,
                "side": "LONG",
                "reason": TURBO_TRAIL_REASON,
            },
        },
    })()

    assert is_profit_lock_reason(TURBO_TRAIL_REASON)
    assert post_exit_reentry_guard.post_exit_reentry_problem(
        account, "LOBSTER/USDT", "LONG", frame, 0.00835,
    ) == "PROFIT_LOCK_REENTRY_COOLDOWN (1/3)"


def test_turbo_trigger_is_audited_with_peak_and_callback_values(tmp_path, monkeypatch):
    audit_path = tmp_path / "order_audit_trail.jsonl"
    monkeypatch.setattr(order_audit_trail, "AUDIT_LOG_FILE", str(audit_path))

    order_audit_trail.OrderAuditTrail.record_exit_trigger(
        symbol="LOBSTER/USDT",
        side="LONG",
        reason=TURBO_TRAIL_REASON,
        position_uid="uid-1",
        data={
            "entry_price": 0.00818,
            "peak_price": 0.00839,
            "exit_price": 0.008348,
            "drawdown_pct": 0.5006,
        },
    )

    entry = json.loads(audit_path.read_text().splitlines()[0])
    assert entry["stage"] == "EXIT_TRIGGER"
    assert entry["data"]["reason"] == TURBO_TRAIL_REASON
    assert entry["data"]["entry_price"] == pytest.approx(0.00818)
    assert entry["data"]["peak_price"] == pytest.approx(0.00839)
    assert entry["data"]["exit_price"] == pytest.approx(0.008348)
    assert entry["data"]["drawdown_pct"] == pytest.approx(0.5006)


def test_turbo_reason_bypasses_only_the_existing_holding_and_pivot_waits():
    assert is_safety_exit_reason(TURBO_TRAIL_REASON)
    assert is_urgent_safety_exit_reason(TURBO_TRAIL_REASON)


def test_final_exit_authority_requires_the_turbo_arm_and_callback_evidence():
    position = _position()
    update_turbo_peak_trailing(position, 0.00839)
    update_turbo_peak_trailing(position, 0.008348)

    assert automated_position_exit_allowed(
        "LOBSTER/USDT", position, {}, TURBO_TRAIL_REASON,
        0.008348, is_manual=True,
    ) is True
    assert automated_position_exit_allowed(
        "LOBSTER/USDT", _position(), {}, TURBO_TRAIL_REASON,
        0.008348, is_manual=True,
    ) is False
