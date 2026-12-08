from __future__ import annotations

import time
import pandas as pd
import pytest

from core.services.lobster_5m_policy import evaluate_lobster_5m_dual_track_entry


def _df(rows: list[dict], timeframe_ms: int) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    frame.attrs.update({"timeframe_ms": timeframe_ms, "is_closed_only": True, "trusted_closed": True})
    return frame


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_track_a_uses_closed_5m_turn_and_same_color_effective_1m_body(side, monkeypatch):
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider

    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {"15m_big_trend": "RANGE"}),
    )
    now_ms = int(time.time() * 1000)
    stamp = now_ms // 60_000 * 60_000 - 60_000
    if side == "LONG":
        mids = [100.0, 99.0, 100.0]
        opening, high, low, close, quote = 100.0, 100.7, 99.9, 100.5, 100.6
    else:
        mids = [100.0, 101.0, 100.0]
        opening, high, low, close, quote = 100.0, 100.1, 99.3, 99.5, 99.4
    ma5_values = (100.1, 100.2) if side == "LONG" else (99.9, 99.8)
    frame_1m = _df([
        {
            "timestamp": stamp - 60_000, "open": opening, "high": high, "low": low,
            "close": close, "atr": 1.0, "kc_middle": 100.0,
            "ma5": ma5_values[0], "ma15": 100.0, "is_closed": True,
        },
        {
            "timestamp": stamp, "open": opening, "high": high, "low": low,
            "close": close, "atr": 1.0, "kc_middle": 100.0,
            "ma5": ma5_values[1], "ma15": 100.0, "is_closed": True,
        },
    ], 60_000)
    frame_1m.attrs["snapshot_ms"] = now_ms
    frame_5m = _df([{
        "timestamp": stamp - 600_000 + i * 300_000,
        "open": mid, "high": mid + 2.0, "low": mid - 2.0, "close": mid,
        "kc_middle": mid, "kc_upper": mid + 2.0, "kc_lower": mid - 2.0,
        "atr": 1.0, "is_closed": True,
    } for i, mid in enumerate(mids)], 300_000)
    frame_15m = _df([{"timestamp": stamp, "close": 100.0}], 900_000)

    result_side, reason, evidence = evaluate_lobster_5m_dual_track_entry(
        frame_1m, frame_5m, frame_15m, quote, quote_timestamp=now_ms,
    )

    assert result_side == side
    assert reason == f"LOBSTER_TRACK_A_TURN_{side}"
    assert evidence["candle_color"] == ("GREEN" if side == "LONG" else "RED")
    assert evidence["turn_up"] is (side == "LONG")
    assert evidence["turn_down"] is (side == "SHORT")


@pytest.mark.parametrize(
    "side,opening,high,low,close,expected",
    [
        ("LONG", 100.0, 100.2, 99.8, 100.05, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL"),
        ("SHORT", 100.0, 100.2, 99.8, 99.95, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL"),
        ("SHORT", 100.0, 100.2, 99.8, 100.1, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL"),
        ("LONG", 100.0, 100.2, 99.8, 99.9, "BLOCKED_LOBSTER_ENTRY_BODY_TOO_SMALL"),
    ],
)
def test_effective_body_and_candle_color_are_symmetric(
    side, opening, high, low, close, expected, monkeypatch,
):
    from core.indicators.dual_timeframe_provider import DualTimeframeProvider

    monkeypatch.setattr(
        DualTimeframeProvider,
        "get_15m_trend",
        staticmethod(lambda _frame: {"15m_big_trend": "RANGE"}),
    )
    now_ms = int(time.time() * 1000)
    stamp = now_ms // 60_000 * 60_000 - 60_000
    frame_1m = _df([{
        "timestamp": stamp, "open": opening, "high": high, "low": low,
        "close": close, "atr": 1.0, "kc_middle": 100.0, "is_closed": True,
    }], 60_000)
    frame_1m.attrs["snapshot_ms"] = now_ms
    frame_5m = _df([{
        "timestamp": stamp - 600_000 + i * 300_000,
        "open": mid, "high": mid + 2, "low": mid - 2, "close": mid,
        "kc_middle": mid, "kc_upper": mid + 2, "kc_lower": mid - 2,
        "atr": 1, "is_closed": True,
    } for i, mid in enumerate([100, 99, 100] if side == "LONG" else [100, 101, 100])], 300_000)
    frame_15m = _df([{"timestamp": stamp}], 900_000)
    quote = close + 0.01 if side == "LONG" else close - 0.01

    _result, reason, _evidence = evaluate_lobster_5m_dual_track_entry(
        frame_1m, frame_5m, frame_15m, quote, quote_timestamp=now_ms,
    )
    assert reason == expected


@pytest.mark.parametrize("side,price,expected", [
    ("LONG", 98.0, "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER"),
    ("SHORT", 102.0, "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER"),
])
def test_executable_adverse_move_triggers_symmetric_two_atr_exit(side, price, expected):
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    position = {
        "side": side, "entry_price": 100.0, "qty": 2.0, "leverage": 5.0,
        "extra": {"entry_atr": 1.0},
    }
    reason, problem, evidence = evaluate_lobster_independent_exit_risk(
        position, pd.DataFrame(), pd.DataFrame(), price,
    )
    assert (reason, problem) == (expected, None)
    assert evidence["threshold_atr"] == 2.0


def test_entry_candle_position_stop_is_disabled():
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    position = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 1.0,
        "extra": {
            "entry_atr": 1.0,
            "lobster_entry_candle_color": "RED",
            "lobster_entry_candle_low": 99.8,
        },
    }
    reason, problem, _evidence = evaluate_lobster_independent_exit_risk(
        position, pd.DataFrame(), pd.DataFrame(), 99.7,
    )
    assert reason is None
    assert problem is None


def test_net_roe_v2_lock_survives_reload_and_triggers_at_floor():
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    position = {
        "symbol": "LOBSTER/USDT", "side": "LONG", "entry_price": 100.0,
        "qty": 10.0, "leverage": 5.0, "initial_margin": 200.0,
        "entry_fee": 0.0, "extra": {"entry_atr": 10.0, "initial_margin": 200.0},
    }
    first_reason, problem, first_evidence = evaluate_lobster_independent_exit_risk(
        position, pd.DataFrame(), pd.DataFrame(), 102.2,
    )
    assert first_reason is None and problem is None
    assert first_evidence["lock"]["profit_lock_active"] is True
    assert first_evidence["lock"]["profit_lock_floor"] == 5.0

    reloaded = {**position, "extra": dict(position["extra"])}
    close_reason, problem, _evidence = evaluate_lobster_independent_exit_risk(
        reloaded, pd.DataFrame(), pd.DataFrame(), 100.8,
    )
    assert problem is None
    assert close_reason == "EXIT_BY_NET_ROE_PROFIT_LOCK"

    from core.services.lobster_5m_policy import lobster_close_authority_problem
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", "EXIT_BY_NET_ROE_PROFIT_LOCK",
        pd.DataFrame(), position=reloaded, current_price=100.8,
    ) is None
    assert lobster_close_authority_problem(
        "LOBSTER/USDT", "LONG", "EXIT_BY_NET_ROE_PROFIT_LOCK",
        pd.DataFrame(), position=reloaded, current_price=101.5,
    ) == "BLOCKED_LOBSTER_NET_ROE_LOCK_NOT_AUTHORIZED"


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_three_atr_black_swan_requires_closed_body_and_opposite_5m_band(side):
    from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk

    stamp = int(time.time() * 1000) // 60_000 * 60_000 - 60_000
    if side == "LONG":
        row = {"timestamp": stamp, "open": 100.0, "high": 100.2, "low": 95.8,
               "close": 96.0, "atr": 1.0, "is_closed": True}
        band = (98.0, 102.0)
        executable = 97.0
    else:
        row = {"timestamp": stamp, "open": 100.0, "high": 104.2, "low": 99.8,
               "close": 104.0, "atr": 1.0, "is_closed": True}
        band = (98.0, 102.0)
        executable = 103.0
    frame_1m = _df([row], 60_000)
    frame_5m = _df([{
        "timestamp": stamp - 600_000 + i * 300_000,
        "open": 100.0, "high": band[1], "low": band[0], "close": 100.0,
        "kc_middle": 100.0, "kc_upper": band[1], "kc_lower": band[0],
        "atr": 1.0, "is_closed": True,
    } for i in range(3)], 300_000)
    position = {
        "side": side, "entry_price": 100.0, "qty": 1.0,
        "extra": {"entry_atr": 10.0},
    }

    reason, problem, _evidence = evaluate_lobster_independent_exit_risk(
        position, frame_1m, frame_5m, executable,
    )
    assert problem is None
    assert reason == "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER"


@pytest.mark.parametrize("live_book", [False, True])
def test_step4_lobster_risk_exit_uses_executable_bid_and_flattens_state(
    live_book, tmp_path, monkeypatch,
):
    import asyncio
    import core.config
    from types import SimpleNamespace
    from core.models.trading_types import IntentType, PositionStateMachine, PositionStatus, Side
    from core.services.symbol_runner import execute_step4_live_waterfall_exit
    from core.models.paper_account_tracker import PaperAccountTracker

    monkeypatch.setattr(core.config, "PORT", 8006)
    monkeypatch.setattr(core.config, "PAPER_TRADING", True)
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: live_book)
    state = PositionStateMachine("LOBSTER/USDT", cooldown_bars_config=0)
    now_ms = int(time.time() * 1000)
    position = state.on_entry(
        Side.LONG, 100.0, 1.0, timestamp_ms=now_ms - 600_000,
        leverage=5.0, extra={"entry_atr": 1.0, "initial_margin": 20.0},
    )
    position.extra.update({"position_id": "lobster-risk-test", "position_uid": "lobster-risk-test"})
    state.position_uid = "lobster-risk-test"
    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "lobster-risk-ledger.jsonl"), auto_resume=False,
    )
    tracker.on_open(
        symbol="LOBSTER/USDT", side="LONG", entry_price=100.0, qty=1.0,
        open_fee=0.0, reason="OPEN_LONG", position_id=position.extra["position_id"],
        position_uid=position.extra["position_uid"],
    )

    class FakeGateway:
        async def execute_intent(self, intent, position=None, current_price=None):
            assert intent.intent_type == IntentType.CLOSE_ALL
            assert intent.reason == "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER"
            assert current_price < 98.0
            return SimpleNamespace(success=True, status="FILLED", message="ok")

    class FakeExchange:
        async def fetch_order_book(self, symbol, limit=20):
            assert symbol
            assert limit == 20
            return {
                "timestamp": now_ms,
                "bids": [[97.9, 2.0]], "asks": [[98.0, 2.0]],
            }

    engine = SimpleNamespace(
        _step4_state_machines={"LOBSTER/USDT": state},
        _channel_exit_frames={}, _macro_trend_frame_5m={},
        _channel_executable_quotes={}, _step4_order_gateway=FakeGateway(),
        execution_exchange=FakeExchange() if live_book else None,
        _step4_close_in_progress=set(), _paper_tracker=tracker,
        account=None, persist_state=False,
    )

    closed = asyncio.run(execute_step4_live_waterfall_exit(
        engine, "LOBSTER/USDT", 97.9, quote_ms=now_ms,
    ))
    assert closed is True
    assert state.status == PositionStatus.NONE
    assert state.current_position is None
