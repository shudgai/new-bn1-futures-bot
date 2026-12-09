from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.models.trading_types import IntentType, Side, TradeIntent


def _df(rows: list[dict], timeframe_ms: int) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame.attrs.update({"timeframe_ms": timeframe_ms, "is_closed_only": True, "trusted_closed": True})
    return frame


def _bar(ts: int, op: float, cl: float, mid: float, *, is_closed: bool = True) -> dict:
    return {
        "timestamp": ts,
        "open": op,
        "high": max(op, cl) + 0.1,
        "low": min(op, cl) - 0.1,
        "close": cl,
        "kc_middle": mid,
        "kc_upper": mid + 1.0,
        "kc_lower": mid - 1.0,
        "atr": 1.0,
        "is_closed": is_closed,
    }


@pytest.mark.parametrize("side,mid3,mid1,op,cl,expected", [
    ("LONG", [100.0, 100.2], [100.0, 100.1], 100.0, 100.5, "LONG"),
    ("LONG", [100.0, 100.2, 100.2], [100.0, 100.1, 100.1], 100.0, 100.5, None),  # flat midline has no direction
    ("LONG", [100.0, 100.2], [100.0, 100.1], 100.5, 100.0, None),   # red K blocks LONG
    ("LONG", [100.2, 100.0], [100.0, 100.1], 100.0, 100.5, None),   # 3m DOWN blocks LONG
    ("SHORT", [100.2, 100.0], [100.1, 100.0], 100.5, 100.0, "SHORT"),
    ("SHORT", [100.2, 100.0, 100.0], [100.1, 100.0, 100.0], 100.5, 100.0, None),  # flat midline has no direction
    ("SHORT", [100.2, 100.0], [100.1, 100.0], 100.0, 100.5, None),  # green K blocks SHORT
    ("SHORT", [100.0, 100.2], [100.1, 100.0], 100.5, 100.0, None),  # 3m UP blocks SHORT
])
def test_3m_1m_kc_midline_entry_rules(side, mid3, mid1, op, cl, expected, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    frame_1m = _df([_bar(base + i * 60_000, op, cl, m) for i, m in enumerate(mid1)], 60_000)
    frame_1m.attrs["df_3m"] = _df([_bar(base + i * 180_000, op, cl, m) for i, m in enumerate(mid3)], 180_000)

    res_side, reason, _ = evaluate_lobster_5m_dual_track_entry(frame_1m, None, None, cl)
    assert res_side == expected
    if expected is not None:
        assert reason == f"LOBSTER_TRACK_3M1M_{expected}"


@pytest.mark.parametrize("side,mids,same_bar,should_close", [
    ("LONG", [100.0, 100.2, 100.1], False, True),   # 1m midline reversed DOWN
    ("LONG", [100.2, 100.1, 100.0], False, False),  # already falling; no new reversal
    ("LONG", [100.0, 100.2, 100.2], False, False),  # flat holds LONG
    ("LONG", [100.0, 100.2, 100.1], True, False),   # same-bar exit forbidden
    ("SHORT", [100.2, 100.0, 100.1], False, True),  # 1m midline reversed UP
    ("SHORT", [100.0, 100.1, 100.2], False, False), # already rising; no new reversal
    ("SHORT", [100.2, 100.0, 100.0], False, False), # flat holds SHORT
    ("SHORT", [100.2, 100.0, 100.1], True, False),  # same-bar exit forbidden
])
def test_1m_kc_midline_only_exit_rules(side, mids, same_bar, should_close, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import (
        lobster_close_authority_problem,
        lobster_htf_midline_exit_evidence,
    )
    from core.services.symbol_runner import _lobster_5m_position_policy_intent

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    frame_1m = _df([_bar(base + i * 60_000, 100.0, 100.0, m) for i, m in enumerate(mids)], 60_000)
    entry_ts = base + (len(mids) - 1) * 60_000 if same_bar else base
    pos = SimpleNamespace(
        is_active=True, side=Side(side), entry_price=100.0, qty=1.0,
        open_timestamp_ms=entry_ts, stop_loss_price=0.0, extra={},
    )

    active, intent = _lobster_5m_position_policy_intent(
        SimpleNamespace(), "LOBSTER/USDT", pos, frame_1m, 100.0,
        TradeIntent(IntentType.NONE, symbol="LOBSTER/USDT"), False,
    )
    assert active is True
    assert intent.is_close is should_close
    if should_close:
        assert intent.reason == "KC_1M_MIDLINE_REVERSAL"
        assert lobster_htf_midline_exit_evidence(
            frame_1m, side, position={"open_timestamp_ms": 0},
        ) is None
        assert lobster_close_authority_problem(
            "LOBSTER/USDT", side, "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
            frame_1m, position=pos,
        ) is None
    else:
        assert intent.intent_type == IntentType.NONE


def test_lobster_no_cooldown_and_qwen_prompt_json(monkeypatch):
    import core.config
    from core.ai_advisor import LocalAIAdvisor, get_qwen_trading_engine_prompt
    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate, post_exit_reentry_problem

    monkeypatch.setattr(core.config, "PORT", 8006)
    prompt = get_qwen_trading_engine_prompt()
    assert "3M KC中軌" in prompt and "1M KC中軌" in prompt and "WAIT" in prompt

    assert post_exit_reentry_problem(SimpleNamespace(positions={}, trades=[]), "LOBSTER/USDT", "LONG", None, 100.0) is None
    closed_trade = {
        "action": "CLOSE_ALL",
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "reason": "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
        "timestamp_ms": 1_800_000_060_000,
    }
    account = SimpleNamespace(
        positions={},
        trades=[closed_trade],
        last_closed_trades={"LOBSTER/USDT": closed_trade},
        last_closed_at={"LOBSTER/USDT": closed_trade["timestamp_ms"]},
    )
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", "SHORT", None, 100.0,
    ) is None
    sm = SimpleNamespace(last_closed_side=Side.LONG, last_exit_candle_ts=1_800_000_000_000)
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", symbol="LOBSTER/USDT",
        current_1m_bar_ms=1_800_000_000_000, signal_bar_ms=1_800_000_000_000,
    )
    assert ok and reason == "PERMIT_LOBSTER_NO_COOLDOWN"

    captured = {}

    def fake_request(payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": json.dumps({"action": "WAIT", "reason": "模型等待"})}}]}

    advisor = LocalAIAdvisor(
        url="http://localhost:1234",
        enabled=True,
        request_fn=fake_request,
    )
    base = 1_800_000_000_000
    frame = _df([
        _bar(base, 100.0, 100.2, 100.0),
        _bar(base + 60_000, 100.2, 100.5, 100.1),
    ], 60_000)
    frame_3m = _df([
        _bar(base, 100.0, 100.1, 100.0),
        _bar(base + 180_000, 100.1, 100.4, 100.2),
    ], 180_000)
    res = asyncio.run(advisor.evaluate_trading_decision(
        symbol="LOBSTER/USDT", timeframe="1m", macro_trend="NEUTRAL",
        position_status="NONE", entry_price=0.0, current_price=100.0,
        holding_hours=0.0, highest_profit_margin=0.0, current_ma3=100.0,
        current_ma15=100.0, ma3_slope=0.0, frame_1m=frame, frame_3m=frame_3m,
    ))
    assert res["action"] == "OPEN_LONG"
    user_payload = json.loads(captured["messages"][1]["content"])
    assert user_payload["closed_1m_candles"][-1]["close"] == 100.5
    assert user_payload["closed_3m_candles"][-1]["kc_middle"] == 100.2
    assert "ma5_slope" not in user_payload
    assert "ma15_slope" not in user_payload
    assert user_payload["deterministic_decision"]["action"] == "OPEN_LONG"


def test_lobster_close_math_gate_only_accepts_closed_1m_midline_reversal(monkeypatch):
    import core.config
    from core.services.math_execution_gate import validate_exit_at_execution

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    frame = _df([
        _bar(base, 100.0, 100.2, 100.0),
        _bar(base + 60_000, 100.0, 100.2, 100.2),
        _bar(base + 120_000, 100.0, 100.2, 100.1),
    ], 60_000)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": base,
    }
    account = SimpleNamespace(
        positions={"LOBSTER/USDT": position},
        position_meta={},
        _channel_exit_frames={"LOBSTER/USDT": frame},
    )

    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 100.0,
        "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
    )[0] is True
    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 100.0,
        "EXIT_INITIAL_ATR_HARD_STOP",
    )[0] is False


def test_lobster_account_firewall_uses_only_3m1m_signal(monkeypatch):
    import core.config
    from core.services.entry_firewall import validate_account_entry
    from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    frame_1m = _df([
        _bar(base, 100.0, 100.2, 100.0),
        _bar(base + 60_000, 100.2, 100.5, 100.1),
    ], 60_000)
    frame_3m = _df([
        _bar(base, 100.0, 100.1, 100.0),
        _bar(base + 180_000, 100.1, 100.4, 100.2),
    ], 180_000)
    side, _, signal = evaluate_lobster_3m1m_entry(
        frame_1m, frame_3m, 100.5, symbol="LOBSTER/USDT",
    )
    signal["valid"] = True
    account = SimpleNamespace(
        positions={}, closing_lock=set(), pending_limit_orders={},
        system_emergency_halt=False, is_halted=False,
    )
    decision = asyncio.run(validate_account_entry(
        account,
        "LOBSTER/USDT",
        side,
        {
            "entry_authority": "LOBSTER_3M1M_KC_MIDLINE",
            "source": "PAPER_ACCOUNT",
            "entry_gate_quote": 100.5,
            "quote_timestamp": time.time(),
            "raw_df": frame_1m,
            "frame_3m": frame_3m,
            "lobster_3m1m_state_entry": signal,
        },
    ))
    assert decision["type"] == "LOBSTER_3M1M_KC_MIDLINE"
    assert decision["side"] == "LONG"
    stale_context = {
        "entry_authority": "LOBSTER_3M1M_KC_MIDLINE",
        "source": "PAPER_ACCOUNT",
        "entry_gate_quote": 100.5,
        "quote_timestamp": time.time() - 10,
        "raw_df": frame_1m,
        "frame_3m": frame_3m,
        "lobster_3m1m_state_entry": signal,
    }
    with pytest.raises(ValueError, match="LOBSTER_3M1M_FINAL_REVALIDATION_FAILED"):
        asyncio.run(validate_account_entry(
            account, "LOBSTER/USDT", side, stale_context,
        ))
    account.manual_review = True
    with pytest.raises(ValueError, match="LOBSTER_3M1M_ACCOUNT_HALTED"):
        asyncio.run(validate_account_entry(
            account, "LOBSTER/USDT", side, {
                **stale_context,
                "quote_timestamp": time.time(),
            },
        ))


def test_lobster_hard_stop_service_does_not_authorize_position_stop(monkeypatch):
    import core.config
    from core.services.exits import hard_stop_service

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(hard_stop_service, "POSITION_HARD_STOPS_ENABLED", True)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "initial_sl": 99.0,
    }
    assert hard_stop_service.hard_stop_reason(position, 98.0) is None


def test_dual_track_exit_strategy_uses_only_lobster_midline(monkeypatch):
    import core.config
    from core.services.exits.dual_track_exit_service import DualTrackExitStrategy

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": base,
    }
    frame = _df([
        _bar(base, 100.0, 100.2, 100.0),
        _bar(base + 60_000, 100.0, 100.2, 100.2),
        _bar(base + 120_000, 100.0, 100.2, 100.1),
    ], 60_000)

    assert DualTrackExitStrategy().evaluate_exit(
        position, frame, current_price=100.0,
    ) == "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL"
    frame.iloc[-1, frame.columns.get_loc("kc_middle")] = 100.2
    assert DualTrackExitStrategy().evaluate_exit(
        position, frame, current_price=100.0,
    ) is None
