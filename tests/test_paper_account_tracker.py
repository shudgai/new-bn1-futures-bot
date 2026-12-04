import os
import json
import tempfile
import pytest
from core.models.paper_account_tracker import PaperAccountTracker, PaperTradeRecord
from core.models.trading_types import PositionStateMachine, PositionStatus, Side, TradeIntent, IntentType
from core.gateway.order_gateway import OrderGateway


def test_paper_account_tracker_initialization():
    tracker = PaperAccountTracker(initial_balance=150.0, order_fraction=0.10, min_order_usdt=5.0, max_order_usdt=20.0)
    assert tracker.initial_balance == 150.0
    assert tracker.current_balance == 150.0
    assert tracker.peak_balance == 150.0
    assert tracker.max_drawdown_pct == 0.0
    assert tracker.total_trades == 0
    assert tracker.winning_trades == 0
    assert tracker.losing_trades == 0


def test_tracker_default_and_production_ledger_paths_are_isolated(tmp_path):
    default_tracker = PaperAccountTracker()
    explicit_tracker = PaperAccountTracker(
        log_file_path=os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "logs",
            "paper_trades.jsonl",
        ),
    )
    expected_root = os.path.realpath(tmp_path)

    assert os.path.commonpath(
        (os.path.realpath(default_tracker.log_file_path), expected_root),
    ) == expected_root
    assert os.path.commonpath(
        (os.path.realpath(explicit_tracker.log_file_path), expected_root),
    ) == expected_root


def test_dynamic_order_notional_sizing():
    tracker = PaperAccountTracker(initial_balance=150.0, order_fraction=0.10, min_order_usdt=5.0, max_order_usdt=20.0)

    # 150 * 0.10 = 15.0 USDT
    assert tracker.calculate_order_notional() == 15.0

    # 100 * 0.10 = 10.0 USDT
    assert tracker.calculate_order_notional(balance=100.0) == 10.0

    # 40 * 0.10 = 4.0 USDT -> clamped to min 5.0 USDT
    assert tracker.calculate_order_notional(balance=40.0) == 5.0

    # 300 * 0.10 = 30.0 USDT -> clamped to max 20.0 USDT
    assert tracker.calculate_order_notional(balance=300.0) == 20.0

    # Critically low balance < 5.0
    assert tracker.calculate_order_notional(balance=3.5) == 3.5

    # Full 98% balance with 5x leverage
    full_tracker = PaperAccountTracker(initial_balance=150.0, order_fraction=0.98, min_order_usdt=5.0, max_order_usdt=10000.0)
    notional_5x = full_tracker.calculate_order_notional(leverage=5.0)
    assert 730.0 <= notional_5x <= 736.0
    assert 146.0 <= (notional_5x / 5.0) <= 147.2

    # Fixed two-symbol deployment allocates half the wallet as margin per coin.
    half_tracker = PaperAccountTracker(initial_balance=150.0, max_order_usdt=10000.0)
    half_notional_5x = half_tracker.calculate_order_notional(
        leverage=5.0,
        order_fraction=0.5,
    )
    assert 74.0 <= (half_notional_5x / 5.0) <= 75.0


def test_trade_settlement_and_drawdown_tracking():
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = os.path.join(tmpdir, "paper_trades.jsonl")
        tracker = PaperAccountTracker(initial_balance=150.0, log_file_path=log_file)

        # 1. 獲利出場 +10.0 USDT
        rec1 = tracker.on_realized_pnl(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=0.0140,
            exit_price=0.0150,
            qty=10000.0,
            realized_pnl=10.0,
            reason="TP_TEST",
        )
        assert tracker.current_balance == 160.0
        assert tracker.peak_balance == 160.0
        assert tracker.max_drawdown_pct == 0.0
        assert tracker.winning_trades == 1
        assert rec1.drawdown_pct == 0.0

        # 2. 止損虧損 -16.0 USDT (160 -> 144, 回撤 16/160 = 10%)
        rec2 = tracker.on_realized_pnl(
            symbol="1000PEPE/USDT",
            side="SHORT",
            entry_price=0.0200,
            exit_price=0.0216,
            qty=10000.0,
            realized_pnl=-16.0,
            reason="SL_TEST",
        )
        assert tracker.current_balance == 144.0
        assert tracker.peak_balance == 160.0
        assert pytest.approx(tracker.max_drawdown_pct, 0.001) == 0.10
        assert tracker.losing_trades == 1
        assert rec2.drawdown_pct == 10.0
        assert rec2.max_drawdown_pct == 10.0

        # 3. 再獲利創高 +36.0 USDT (144 -> 180, 回撤歸零，歷史最大回撤仍保持 10%)
        rec3 = tracker.on_realized_pnl(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=0.0140,
            exit_price=0.0176,
            qty=10000.0,
            realized_pnl=36.0,
            reason="TRAIL_TP",
        )
        assert tracker.current_balance == 180.0
        assert tracker.peak_balance == 180.0
        assert pytest.approx(tracker.max_drawdown_pct, 0.001) == 0.10
        assert rec3.drawdown_pct == 0.0
        assert rec3.max_drawdown_pct == 10.0

        # 檢查統計摘要
        summary = tracker.get_summary()
        assert summary["total_trades"] == 3
        assert summary["winning_trades"] == 2
        assert summary["losing_trades"] == 1
        assert summary["win_rate_pct"] == 66.67
        assert summary["current_balance"] == 180.0
        assert summary["peak_balance"] == 180.0
        assert summary["max_drawdown_pct"] == 10.0
        assert summary["total_realized_pnl"] == 30.0

        # 檢查 JSONL 寫入
        assert os.path.exists(log_file)
        with open(log_file, "r", encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        assert len(lines) == 3
        assert lines[0]["realized_pnl"] == 10.0
        assert lines[1]["realized_pnl"] == -16.0
        assert lines[2]["realized_pnl"] == 36.0


def test_reconciliation_settlement_integration(monkeypatch):
    import asyncio
    import time

    from core.services.exits import hard_stop_service
    monkeypatch.setattr(hard_stop_service, "POSITION_HARD_STOPS_ENABLED", True)

    async def _run():
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = os.path.join(tmpdir, "paper_trades.jsonl")
            tracker = PaperAccountTracker(initial_balance=150.0, log_file_path=log_file)
            sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=2)
            gateway = OrderGateway()
            entry_bar_ms = int(time.time() * 1000) // 60_000 * 60_000

            # 開倉
            sm.on_entry(
                side=Side.LONG,
                entry_price=0.0150,
                qty=1000.0,
                leverage=5.0,
                stop_loss_price=0.0145,
                take_profit_price=0.0160,
                extra={"entry_candle_open_time_ms": entry_bar_ms},
            )
            gateway._active_stop_losses["龙虾/USDT"] = "sl_mock_123"

            # 報價跌破止損價 0.0145 -> 觸發模擬對帳止損 (以即時行情 0.0144 模擬滑價成交)
            rec_res = await gateway.reconcile_position(
                symbol="龙虾/USDT",
                state_machine=sm,
                current_quote=0.0144,
                current_candle_open_time_ms=entry_bar_ms + 60_000,
            )
            assert rec_res["reconciled"] is True
            assert rec_res["event"] == "STOP_LOSS_TRIGGERED"
            assert rec_res["entry_price"] == 0.0150
            assert rec_res["exit_price"] == 0.0144
            assert rec_res["qty"] == 1000.0
            assert pytest.approx(rec_res["realized_pnl"], 0.001) == -0.6

            # 模擬 symbol_runner 呼叫 tracker
            tracker.on_realized_pnl(
                symbol="龙虾/USDT",
                side=rec_res["side"],
                entry_price=rec_res["entry_price"],
                exit_price=rec_res["exit_price"],
                qty=rec_res["qty"],
                realized_pnl=rec_res["realized_pnl"],
                reason=rec_res["event"],
                extra={"source": "RECONCILIATION"},
            )

            assert tracker.current_balance == 149.4
            assert tracker.losing_trades == 1
            assert tracker.total_trades == 1

    asyncio.run(_run())


def test_tracker_position_uid_is_idempotent_and_restores_open_close_index():
    with tempfile.TemporaryDirectory() as tmpdir:
        log_file = os.path.join(tmpdir, "paper_trades.jsonl")
        tracker = PaperAccountTracker(initial_balance=150.0, log_file_path=log_file)
        opened = tracker.on_open(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=100.0,
            qty=1.0,
            open_fee=0.1,
            reason="OPEN_LONG",
            extra={"position_snapshot": {"symbol": "龙虾/USDT"}},
            position_id="position-1",
            trade_uid="position-1:OPEN",
        )
        repeated_open = tracker.on_open(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=100.0,
            qty=1.0,
            open_fee=0.1,
            reason="OPEN_LONG",
            position_id="position-1",
            trade_uid="position-1:OPEN",
        )
        assert repeated_open is opened
        assert tracker.current_balance == pytest.approx(149.9)
        assert len(tracker.get_open_position_records("龙虾/USDT")) == 1

        closed = tracker.on_realized_pnl(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=100.0,
            exit_price=101.0,
            qty=1.0,
            realized_pnl=1.0,
            close_fee=0.1,
            reason="CLOSE_LONG",
            extra={"action": "CLOSE_ALL"},
            position_id="position-1",
            trade_uid="position-1:CLOSE",
        )
        repeated_close = tracker.on_realized_pnl(
            symbol="龙虾/USDT",
            side="LONG",
            entry_price=100.0,
            exit_price=101.0,
            qty=1.0,
            realized_pnl=1.0,
            close_fee=0.1,
            reason="CLOSE_LONG",
            extra={"action": "CLOSE_ALL"},
            position_id="position-1",
            trade_uid="position-1:CLOSE",
        )
        assert repeated_close is closed
        assert tracker.current_balance == pytest.approx(150.8)
        assert tracker.get_open_position_records("龙虾/USDT") == []

        restored = PaperAccountTracker(
            initial_balance=150.0,
            log_file_path=log_file,
            auto_resume=True,
        )
        assert restored.get_open_position_records("龙虾/USDT") == []
        assert restored.get_closed_position_record("position-1") is not None
        assert restored.current_balance == pytest.approx(150.8)


def test_partial_close_ledger_recovers_remaining_position_after_restart(tmp_path):
    from core.services.symbol_runner import _reconcile_step4_ledger_state

    log_file = str(tmp_path / "paper_trades.jsonl")
    tracker = PaperAccountTracker(
        initial_balance=150.0,
        log_file_path=log_file,
    )
    initial_snapshot = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "status": "OPEN",
        "entry_price": 100.0,
        "qty": 10.0,
        "leverage": 5.0,
        "margin": 200.0,
        "open_timestamp_ms": 1_700_000_000_000,
        "extra": {"position_id": "partial-position"},
    }
    tracker.on_open(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        qty=10.0,
        open_fee=0.0,
        reason="OPEN_LONG",
        extra={"position_snapshot": initial_snapshot},
        position_id="partial-position",
        trade_uid="partial-position:OPEN",
    )
    remaining_snapshot = dict(initial_snapshot, qty=5.0)
    tracker.on_realized_pnl(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        exit_price=101.0,
        qty=5.0,
        realized_pnl=5.0,
        reason="PARTIAL_TP",
        extra={
            "action": "CLOSE_PARTIAL",
            "position_snapshot": remaining_snapshot,
        },
        position_id="partial-position",
        trade_uid="partial-position:PARTIAL:fill-1",
    )

    open_state = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    open_state.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=10.0,
        extra={"position_id": "partial-position"},
    )
    assert _reconcile_step4_ledger_state(
        open_state, tracker, "龙虾/USDT", persist=False,
    ) is False
    assert open_state.current_position.qty == pytest.approx(5.0)

    restarted_state = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    reloaded_tracker = PaperAccountTracker(
        initial_balance=150.0,
        log_file_path=log_file,
        auto_resume=True,
    )
    assert _reconcile_step4_ledger_state(
        restarted_state, reloaded_tracker, "龙虾/USDT", persist=False,
    ) is False
    assert restarted_state.current_position.qty == pytest.approx(5.0)


def test_manual_open_ledger_accepts_tracker_price_rounding(tmp_path):
    from core.services.symbol_runner import _reconcile_step4_ledger_state

    tracker = PaperAccountTracker(
        initial_balance=150.0,
        log_file_path=str(tmp_path / "paper_trades.jsonl"),
    )
    tracker.on_open(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=0.0140014,
        qty=1000.0,
        open_fee=0.0,
        reason="MANUAL_OPEN",
        position_id="manual-position",
    )
    assert tracker.get_open_position_records("龙虾/USDT")[0].entry_price == 0.014001

    state = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    state.on_entry(
        side=Side.LONG,
        entry_price=0.0140014,
        qty=1000.0,
        extra={"position_id": "manual-position"},
    )
    assert _reconcile_step4_ledger_state(
        state, tracker, "龙虾/USDT", persist=False,
    ) is False

    mismatched_state = PositionStateMachine(
        symbol="龙虾/USDT",
        cooldown_bars_config=0,
    )
    mismatched_state.on_entry(
        side=Side.LONG,
        entry_price=0.014002,
        qty=1000.0,
        extra={"position_id": "manual-position"},
    )
    with pytest.raises(RuntimeError, match="open ledger does not match state"):
        _reconcile_step4_ledger_state(
            mismatched_state, tracker, "龙虾/USDT", persist=False,
        )
