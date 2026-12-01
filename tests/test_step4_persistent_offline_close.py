import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import PositionStateMachine, PositionStatus, Side
from core.paper_account import PaperAccount
from core.services.offline_close_coordinator import OfflineCloseCoordinator
from core.services.symbol_runner import execute_step4_live_waterfall_exit
from core.services.unified_execution_saga import SQLiteExecutionStore


def _make_paper_close_engine(tmp_path):
    symbol = "龙虾/USDT"
    position_uid = "paper-step4-close"
    opened_at = int(time.time() * 1000) - 60_000
    state_machine = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
    state_machine.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=1.0,
        timestamp_ms=opened_at,
        extra={"position_id": position_uid, "position_uid": position_uid},
    )
    state_machine.position_uid = position_uid
    state_machine._state_filepath = str(tmp_path / "state.json")

    account = object.__new__(PaperAccount)
    account.balance = account.available_balance = 980.0
    account.realized_pnl = 0.0
    account.positions = {
        symbol: {
            "symbol": symbol, "side": "LONG", "qty": 1.0, "entry_price": 100.0,
            "margin": 20.0, "position_id": position_uid, "position_uid": position_uid,
        },
    }
    account.position_meta = {symbol: {"position_id": position_uid, "position_uid": position_uid}}
    account.closing_lock = set()
    account.pending_limit_orders = {}
    account.manual_review = account.reconciliation_required = False
    account.save_state = Mock()

    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False,
    )
    tracker.on_open(
        symbol=symbol, side="LONG", entry_price=100.0, qty=1.0, open_fee=0.0,
        reason="test", position_id=position_uid, position_uid=position_uid,
    )
    store = SQLiteExecutionStore(str(tmp_path / "execution.db"))
    store.update_cas_state(
        symbol, expected_revision=0, status="OPEN",
        position_uid=position_uid, side="LONG",
    )
    old_gateway = SimpleNamespace(execute_intent=AsyncMock())
    engine = SimpleNamespace(
        account=account,
        persist_state=True,
        _step4_state_machines={symbol: state_machine},
        _paper_tracker=tracker,
        _sqlite_exec_store=store,
        _step4_order_gateway=old_gateway,
    )
    return engine, state_machine, account, tracker, store, old_gateway


def _allow_dry_run(monkeypatch):
    monkeypatch.setattr("core.config.PAPER_TRADING", True)
    monkeypatch.setattr("core.gateway.order_gateway.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr("core.services.offline_close_coordinator.is_live_trading_allowed", lambda: False)
    monkeypatch.setattr(
        "core.services.exits.tick_hard_stop.evaluate_tick_hard_stop",
        lambda *args, **kwargs: (True, "TICK_HARD_STOP_TEST", {"current_net_roe": -1.0}),
    )


def test_persistent_step4_paper_close_uses_idempotent_offline_coordinator(tmp_path, monkeypatch):
    _allow_dry_run(monkeypatch)
    engine, state_machine, account, tracker, store, old_gateway = _make_paper_close_engine(tmp_path)
    now_ms = int(time.time() * 1000)

    closed = asyncio.run(
        execute_step4_live_waterfall_exit(engine, "龙虾/USDT", 99.0, now_ms)
    )

    assert closed is True
    assert state_machine.current_position is None
    assert state_machine.last_exit_candle_ts == now_ms // 60_000 * 60_000
    assert not account.positions
    assert tracker.get_closed_position_record("paper-step4-close") is not None
    assert store.get_cas_state("龙虾/USDT")["status"] == "CLOSED"
    transaction = store.get_unresolved_transactions("龙虾/USDT")
    assert not transaction
    restored_state = PositionStateMachine.load_from_file(
        state_machine._state_filepath, symbol="龙虾/USDT",
    )
    assert restored_state.status == PositionStatus.NONE
    assert restored_state.last_exit_candle_ts == now_ms // 60_000 * 60_000
    assert store.claim_close_transaction(
        symbol="龙虾/USDT", position_uid="paper-step4-close",
        side="LONG", requested_qty=1.0,
    ) is None
    old_gateway.execute_intent.assert_not_awaited()
    account.save_state.assert_called_once()


def test_persistent_step4_close_timeout_is_quarantined_without_retry(tmp_path, monkeypatch):
    _allow_dry_run(monkeypatch)
    engine, state_machine, account, tracker, store, _ = _make_paper_close_engine(tmp_path)
    coordinator = OfflineCloseCoordinator(store)

    async def lost_response(*args, **kwargs):
        raise TimeoutError("simulated lost response")

    monkeypatch.setattr(coordinator.gateway, "execute_intent", lost_response)
    engine._offline_close_coordinator = coordinator
    now_ms = int(time.time() * 1000)

    closed = asyncio.run(
        execute_step4_live_waterfall_exit(engine, "龙虾/USDT", 99.0, now_ms)
    )

    assert closed is False
    assert state_machine.current_position is not None
    assert state_machine.status.value == "CLOSING"
    assert account.reconciliation_required and state_machine.reconciliation_required
    assert account.positions
    assert tracker.get_closed_position_record("paper-step4-close") is None
    assert store.get_cas_state("龙虾/USDT")["manual_review"] == 1
    unresolved = store.get_unresolved_transactions("龙虾/USDT")
    assert len(unresolved) == 1 and unresolved[0]["stage"] == "CLOSE_SUBMITTED_UNKNOWN"
    assert store.claim_close_transaction(
        symbol="龙虾/USDT", position_uid="paper-step4-close",
        side="LONG", requested_qty=1.0,
    ) is None
