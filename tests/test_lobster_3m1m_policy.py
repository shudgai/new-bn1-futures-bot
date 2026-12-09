from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.models.trading_types import Side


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


def _dual_exit_frames(side: str):
    base = 1_800_000_000_000
    expected = "UP" if side == "SHORT" else "DOWN"
    mids_1m = [100.0, 100.1, 100.2] if expected == "UP" else [100.2, 100.1, 100.0]
    mids_3m = [100.0, 100.2] if expected == "UP" else [100.2, 100.0]
    frame_1m = _df([
        _bar(base + 120_000 + i * 60_000, 100.0, 100.0, mid)
        for i, mid in enumerate(mids_1m)
    ], 60_000)
    frame_3m = _df([
        _bar(base - 60_000 + i * 180_000, 100.0, 100.0, mid)
        for i, mid in enumerate(mids_3m)
    ], 180_000)
    final_5m_close = 102.0 if side == "SHORT" else 98.0
    closes_5m = [100.0] * 9 + [final_5m_close]
    frame_5m = _df([
        _bar(base - 9 * 300_000 + i * 300_000, close, close, 100.0)
        for i, close in enumerate(closes_5m)
    ], 300_000)
    frame_1m.attrs.update({
        "df_3m": frame_3m,
        "df_5m": frame_5m,
        "snapshot_ms": base + 300_000,
    })
    return base, frame_1m, frame_3m, frame_5m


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


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_dual_midline_exit_is_state_based_and_works_at_a_loss(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import (
        lobster_close_authority_problem,
        lobster_htf_midline_exit_evidence,
    )
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame_1m, frame_3m, frame_5m = _dual_exit_frames(side)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": side,
        "entry_price": 100.0,
        "qty": 1.0,
        "leverage": 5.0,
        "open_timestamp_ms": base - 600_000,
        "extra": {},
    }
    current_price = 101.0 if side == "SHORT" else 99.0
    evidence = lobster_htf_midline_exit_evidence(
        frame_1m, side, position, frame_3m=frame_3m, frame_5m=frame_5m,
    )
    assert evidence is not None
    assert evidence["direction_1m"] == evidence["direction_3m"]
    assert (
        evidence["close_5m"] > evidence["ema10_5m"]
        if side == "SHORT"
        else evidence["close_5m"] < evidence["ema10_5m"]
    )

    reason, ratio, details = evaluate_lobster_three_layer_exit(
        frame_1m, position, current_price,
        frame_3m=frame_3m, frame_5m=frame_5m,
        now_ms=base + 300_000,
    )
    assert reason == "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL"
    assert ratio == 1.0
    assert details["net_roe"] < 0
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", side, reason, frame_1m, frame_5m,
        position=position, current_price=current_price, frame_3m=frame_3m,
    ) is None


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_dual_midline_exit_requires_macro_ema10_and_closed_bars(side, monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import lobster_htf_midline_exit_evidence

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame_1m, frame_3m, frame_5m = _dual_exit_frames(side)
    position = {"side": side, "open_timestamp_ms": base - 600_000}

    frame_5m.iloc[-1, frame_5m.columns.get_loc("close")] = 100.0
    assert lobster_htf_midline_exit_evidence(
        frame_1m, side, position, frame_3m=frame_3m, frame_5m=frame_5m,
    ) is None

    _, frame_1m, frame_3m, frame_5m = _dual_exit_frames(side)
    position["open_timestamp_ms"] = base + 1
    assert lobster_htf_midline_exit_evidence(
        frame_1m, side, position, frame_3m=frame_3m, frame_5m=frame_5m,
        now_ms=base + 240_000,
    ) is None


def test_outer_kc_turn_exit_passes_lobster_close_authority(monkeypatch):
    import core.config
    from core.services.lobster_5m_policy import (
        lobster_close_authority_problem,
        lobster_midline_exit_reason,
    )
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit

    monkeypatch.setattr(core.config, "PORT", 8006)
    base = 1_800_000_000_000
    frame = _df([
        {
            "timestamp": base, "open": 100.0, "high": 102.0,
            "low": 100.0, "close": 101.8,
            "kc_upper": 101.5, "kc_middle": 100.0, "kc_lower": 98.5,
        },
        {
            "timestamp": base + 60_000, "open": 101.8, "high": 101.9,
            "low": 101.2, "close": 101.4,
            "kc_upper": 101.5, "kc_middle": 100.1, "kc_lower": 98.6,
        },
    ], 60_000)
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "leverage": 5.0,
        "open_timestamp_ms": base - 300_000,
        "extra": {},
    }

    reason, ratio, _ = evaluate_lobster_three_layer_exit(
        frame, position, 101.4,
    )
    assert reason == "KC_OUTER_PEAK_TURN"
    assert ratio == 1.0
    assert lobster_midline_exit_reason("LOBSTER/USDT", reason)
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", reason, frame,
        position=position, current_price=101.4,
    ) is None
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "SHORT", reason, frame,
        position=position, current_price=101.4,
    ) == "BLOCKED_LOBSTER_OUTER_KC_TURN_UNCONFIRMED"


def test_chart_macro_line_uses_the_same_closed_5m_ema10():
    from core.services.mapped_5m_kc import (
        closed_5m_ema10_evidence,
        rolling_mapped_5m_ema10,
    )

    base, frame_1m, _, frame_5m = _dual_exit_frames("SHORT")
    evidence = closed_5m_ema10_evidence(frame_5m)
    assert evidence is not None
    extended_1m = pd.concat([
        frame_1m,
        pd.DataFrame([_bar(base + 300_000, 100.0, 100.0, 100.0)]),
    ], ignore_index=True)
    extended_1m.attrs.update(frame_1m.attrs)

    mapped = rolling_mapped_5m_ema10(extended_1m, frame_5m)
    assert mapped[-1] == pytest.approx(evidence["ema10"])
    frame_5m.attrs["timeframe_ms"] = 900_000
    assert closed_5m_ema10_evidence(frame_5m) is None


def test_lobster_post_exit_requires_fresh_1m_signal_and_qwen_prompt_json(monkeypatch):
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
        "reason": "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL",
        "timestamp_ms": 1_800_000_030_000,
    }
    account = SimpleNamespace(
        positions={},
        trades=[closed_trade],
        last_closed_trades={"LOBSTER/USDT": closed_trade},
        last_closed_at={"LOBSTER/USDT": closed_trade["timestamp_ms"]},
    )
    base = 1_800_000_000_000
    stale_frame = _df([_bar(base - 60_000, 100.0, 100.1, 100.0)], 60_000)
    stale_frame.attrs["snapshot_ms"] = base + 30_000
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", "SHORT", stale_frame, 100.0,
    ) == "BLOCKED_LOBSTER_POST_EXIT_COOLDOWN"
    sm = SimpleNamespace(
        last_closed_side=Side.LONG,
        last_closed_timestamp_ms=base + 30_000,
    )
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", symbol="LOBSTER/USDT",
        current_1m_bar_ms=base, signal_bar_ms=base - 60_000,
        frame_1m=stale_frame,
    )
    assert not ok and reason == "BLOCKED_LOBSTER_POST_EXIT_COOLDOWN"
    fresh_frame = _df([_bar(base + 60_000, 100.0, 100.1, 100.0)], 60_000)
    fresh_frame.attrs["snapshot_ms"] = base + 120_000
    assert post_exit_reentry_problem(
        account, "LOBSTER/USDT", "SHORT", fresh_frame, 100.0,
    ) is None
    ok, reason, _ = evaluate_post_exit_5m_reentry_gate(
        state_machine=sm, target_side="LONG", symbol="LOBSTER/USDT",
        current_1m_bar_ms=base + 60_000, signal_bar_ms=base + 60_000,
        frame_1m=fresh_frame,
    )
    assert ok and reason == "PERMIT_LOBSTER_POST_EXIT_1M_COOLDOWN"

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


def test_lobster_close_math_gate_requires_dual_midline_and_macro_ema10(monkeypatch):
    import core.config
    from core.services.math_execution_gate import validate_exit_at_execution

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame, frame_3m, frame_5m = _dual_exit_frames("SHORT")
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "SHORT",
        "entry_price": 100.0,
        "open_timestamp_ms": base - 600_000,
    }
    account = SimpleNamespace(
        positions={"LOBSTER/USDT": position},
        position_meta={},
        _channel_exit_frames={"LOBSTER/USDT": frame},
        _macro_trend_frame_3m={"LOBSTER/USDT": frame_3m},
        _macro_trend_frame_5m={"LOBSTER/USDT": frame_5m},
    )

    assert validate_exit_at_execution(
        account, "LOBSTER/USDT", position, 101.0,
        "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL",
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


def test_dual_track_exit_strategy_uses_dual_midline_and_ema10(monkeypatch):
    import core.config
    from core.services.exits.dual_track_exit_service import DualTrackExitStrategy

    monkeypatch.setattr(core.config, "PORT", 8006)
    base, frame, frame_3m, frame_5m = _dual_exit_frames("LONG")
    position = {
        "symbol": "LOBSTER/USDT",
        "side": "LONG",
        "entry_price": 100.0,
        "open_timestamp_ms": base - 600_000,
        "extra": {},
    }

    assert DualTrackExitStrategy().evaluate_exit(
        position, frame, current_price=99.0,
        frame_3m=frame_3m, frame_5m=frame_5m,
    ) == "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL"
    frame.iloc[-1, frame.columns.get_loc("kc_middle")] = 100.2
    assert DualTrackExitStrategy().evaluate_exit(
        position, frame, current_price=99.0,
        frame_3m=frame_3m, frame_5m=frame_5m,
    ) is None
