import asyncio
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from core.models.paper_account_tracker import PaperAccountTracker
from core.models.trading_types import (
    IntentType,
    PositionStateMachine,
    PositionStatus,
    Side,
    TradeIntent,
)
from core.paper_account import PaperAccount
from core.services.exits.staged_profit_lock import evaluate_net_roi_staged_profit_lock
from core.services.paper_dual_trend_policy import update_wave_direction
from core.services.symbol_runner import _run_step4_dry_run_pipeline
from core.services.unified_execution_saga import (
    SQLiteCASConflictError,
    SQLiteExecutionStore,
    UnifiedExecutionCoordinator,
    _sync_paper_account_open,
    reconcile_three_way_startup,
)


def _empty_paper_account() -> PaperAccount:
    acct = object.__new__(PaperAccount)
    acct.balance = 1000.0
    acct.available_balance = 1000.0
    acct.realized_pnl = 0.0
    acct.positions = {}
    acct.position_meta = {}
    acct.closing_lock = set()
    acct.last_closed_at = {}
    acct.last_closed_side = {}
    acct._step4_entry_in_progress = set()
    acct._step4_close_in_progress = set()
    acct._paper_cross_entry_locks = {}
    acct.manual_review = False
    acct.reconciliation_required = False
    acct.manual_review_reason = ""
    return acct


def test_step4_paper_sync_preserves_actual_open_timestamp_for_exits_and_charts():
    import math
    import pandas as pd

    from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
    from core.services.exits.authorized_position_exit import strategy_exit_bar_block_reason
    from core.services.symbol_runner import _repair_step4_account_open_timestamp

    account = _empty_paper_account()
    now_ms = time.time() * 1000
    bar_ms = math.floor(now_ms / 60_000) * 60_000
    opened_ms = int(now_ms - 5_000)
    _sync_paper_account_open(
        account,
        "龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        qty=2.0,
        leverage=5.0,
        margin=40.0,
        position_uid="position-open-time-1",
        open_timestamp_ms=opened_ms,
        persist=False,
    )

    position = account.positions["龙虾/USDT"]
    metadata = account.position_meta["龙虾/USDT"]
    assert position["open_timestamp_ms"] == opened_ms
    assert position["open_timestamp"] == opened_ms / 1000.0
    assert metadata["open_timestamp_ms"] == opened_ms
    assert strategy_exit_bar_block_reason(position, metadata) != "VETO_EXIT_OPEN_TIME_INVALID"

    position.pop("open_timestamp_ms")
    position.pop("open_timestamp")
    metadata.pop("open_timestamp_ms")
    metadata.pop("open_timestamp")
    state_machine = PositionStateMachine(symbol="龍蝦/USDT", cooldown_bars_config=0)
    state_machine.position_uid = "position-open-time-1"
    state_machine.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=2.0,
        leverage=5.0,
        margin=40.0,
        timestamp_ms=opened_ms,
        extra={"position_uid": "position-open-time-1"},
    )
    assert _repair_step4_account_open_timestamp(
        state_machine, account, "龍蝦/USDT", persist=False,
    )
    assert position["open_timestamp_ms"] == opened_ms
    assert metadata["open_timestamp"] == opened_ms / 1000.0

    frame = pd.DataFrame([
        {
            "timestamp": bar_ms - 60_000, "open": 100.0, "high": 101.0,
            "low": 99.0, "close": 100.0, "atr": 2.0, "kc_middle": 99.0,
            "is_closed": True,
        },
        {
            "timestamp": bar_ms, "open": 100.0, "high": 100.0,
            "low": 95.9, "close": 96.0, "atr": 99.0, "kc_middle": math.nan,
            "is_closed": False,
        },
    ])
    frame.attrs.update(
        timeframe_ms=60_000,
        snapshot_ms=now_ms,
        live_kc_middle=99.0,
        live_kc_middle_bar_timestamp=bar_ms,
    )
    assert live_adverse_waterfall_evidence(position, frame, 96.0) is not None


def test_sqlite_cas_conflict_and_idempotent_transaction(tmp_path):
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    s0 = store.get_cas_state("龙虾/USDT")
    assert s0["revision"] == 0

    s1 = store.update_cas_state("龙虾/USDT", expected_revision=0, status="OPEN", position_uid="uid-1")
    assert s1["revision"] == 1
    assert s1["position_uid"] == "uid-1"

    with pytest.raises(SQLiteCASConflictError):
        store.update_cas_state("龙虾/USDT", expected_revision=0, status="NONE")

    tx1 = store.create_transaction(
        transaction_id="tx-fixed-1",
        flip_transaction_id="tx-fixed-1",
        symbol="龙虾/USDT",
        position_uid="uid-1",
        action="FLIP_TO_SHORT",
        stage="FLIP_PREPARED",
    )
    tx1_dup = store.create_transaction(
        transaction_id="tx-fixed-1",
        flip_transaction_id="tx-fixed-1",
        symbol="龙虾/USDT",
        position_uid="uid-1",
        action="FLIP_TO_SHORT",
        stage="FLIP_PREPARED",
    )
    assert tx1["transaction_id"] == tx1_dup["transaction_id"]
    assert tx1["revision"] == 1


def test_three_way_reconciliation_halts_on_mismatch_without_mutating_ledger(tmp_path):
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False)
    tracker.on_open(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        qty=10.0,
        open_fee=0.4,
        reason="OPEN_LONG",
        position_id="uid-orphan-1",
        position_uid="uid-orphan-1",
        trade_uid="uid-orphan-1:OPEN",
    )
    account = _empty_paper_account()  # PaperAccount shows NO position while Tracker has OPEN
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)

    rep1 = reconcile_three_way_startup("龙虾/USDT", account, sm, tracker, store=store, persist=False)
    assert rep1.reconciled is False
    assert rep1.reconciliation_required is True
    assert rep1.manual_review is True
    assert account.manual_review is True
    assert sm.manual_review is True
    # Must NOT auto-delete tracker OPEN record
    assert len(tracker.get_open_position_records("龙虾/USDT")) == 1

    # Idempotent re-run produces same halt state
    rep2 = reconcile_three_way_startup("龙虾/USDT", account, sm, tracker, store=store, persist=False)
    assert rep2.manual_review is True
    assert len(tracker.get_open_position_records("龙虾/USDT")) == 1


def test_atomic_flip_saga_full_partial_unknown_and_open_failed(tmp_path):
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    coordinator = UnifiedExecutionCoordinator(store=store)

    def _setup(qty=100.0):
        account = _empty_paper_account()
        tracker = PaperAccountTracker(log_file_path=str(tmp_path / f"trades_{time.time_ns()}.jsonl"), auto_resume=False)
        sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
        uid = "uid-long-orig"
        sm.on_entry(
            side=Side.LONG,
            entry_price=10.0,
            qty=qty,
            leverage=5.0,
            margin=200.0,
            timestamp_ms=1_700_000_000_000,
            extra={"position_id": uid, "position_uid": uid},
        )
        account.positions["龙虾/USDT"] = {
            "symbol": "龙虾/USDT", "side": "LONG", "qty": qty,
            "entry_price": 10.0, "leverage": 5.0, "margin": 200.0,
            "position_id": uid, "position_uid": uid,
        }
        tracker.on_open(
            symbol="龙虾/USDT", side="LONG", entry_price=10.0, qty=qty,
            open_fee=0.4, reason="OPEN_LONG", position_id=uid, position_uid=uid,
            trade_uid=f"{uid}:OPEN",
        )
        close_intent = TradeIntent(IntentType.CLOSE_ALL, symbol="龙虾/USDT", side=Side.LONG, price=10.2, reason="TRUE_PIVOT_MIDLINE_REVERSAL")
        open_intent = TradeIntent(IntentType.OPEN_SHORT, symbol="龙虾/USDT", side=Side.SHORT, price=10.2, amount_usdt=1000.0, reason="FLIP_TO_SHORT")
        return account, tracker, sm, close_intent, open_intent

    # 1. Full atomic flip
    account, tracker, sm, ci, oi = _setup(100.0)
    class _FullGateway:
        async def execute_intent(self, intent, position=None, current_price=None):
            if intent.is_close:
                return SimpleNamespace(success=True, status="FILLED", qty=100.0, price=10.2, timestamp_ms=1_700_000_060_000, order_id="c1")
            return SimpleNamespace(success=True, status="FILLED", qty=98.0, price=10.2, timestamp_ms=1_700_000_060_100, order_id="o1")

    res = asyncio.run(coordinator.execute_atomic_flip(
        gateway=_FullGateway(), account=account, state_machine=sm, tracker=tracker,
        symbol="龙虾/USDT", close_intent=ci, open_intent=oi,
        current_price=10.2, taker_fee_rate=0.0005, leverage=5.0,
        candle_open_ms=1_700_000_060_000, persist=False,
    ))
    assert res.success is True
    assert res.stage == "FLIP_COMPLETED"
    assert res.old_position_uid == "uid-long-orig"
    assert res.new_position_uid and res.new_position_uid != res.old_position_uid
    assert sm.current_position.side == Side.SHORT
    assert sm.re_entry_count_in_wave == 0
    assert account.positions["龙虾/USDT"]["position_uid"] == res.new_position_uid

    # 2. Partial close (60 of 100) -> MUST NOT open SHORT
    account2, tracker2, sm2, ci2, oi2 = _setup(100.0)
    class _PartialGateway:
        calls = 0
        async def execute_intent(self, intent, position=None, current_price=None):
            self.calls += 1
            return SimpleNamespace(success=False, status="PARTIALLY_FILLED", qty=60.0, price=10.2, timestamp_ms=1_700_000_060_000, order_id="p1")

    pgw = _PartialGateway()
    res_p = asyncio.run(coordinator.execute_atomic_flip(
        gateway=pgw, account=account2, state_machine=sm2, tracker=tracker2,
        symbol="龙虾/USDT", close_intent=ci2, open_intent=oi2,
        current_price=10.2, taker_fee_rate=0.0005, leverage=5.0,
        candle_open_ms=1_700_000_060_000, persist=False,
    ))
    assert res_p.success is False
    assert res_p.stage == "MANUAL_REVIEW"
    assert res_p.manual_review is True
    assert res_p.confirmed_old_position_qty == pytest.approx(40.0)
    assert pgw.calls == 1  # Never called OPEN
    assert sm2.current_position.side == Side.LONG
    assert sm2.current_position.qty == pytest.approx(40.0)
    assert sm2.manual_review is True
    assert sm2.reconciliation_required is True
    assert account2.positions["龙虾/USDT"]["qty"] == pytest.approx(40.0)
    assert account2.manual_review is True
    assert account2.reconciliation_required is True

    # 3. CLOSE UNKNOWN -> MANUAL_REVIEW, no opposite open
    account3, tracker3, sm3, ci3, oi3 = _setup(100.0)
    class _UnknownGateway:
        async def execute_intent(self, intent, position=None, current_price=None):
            return SimpleNamespace(success=False, status="UNKNOWN", qty=0.0, price=0.0, order_id="u1")

    res_u = asyncio.run(coordinator.execute_atomic_flip(
        gateway=_UnknownGateway(), account=account3, state_machine=sm3, tracker=tracker3,
        symbol="龙虾/USDT", close_intent=ci3, open_intent=oi3,
        current_price=10.2, taker_fee_rate=0.0005, leverage=5.0,
        candle_open_ms=1_700_000_060_000, persist=False,
    ))
    assert res_u.success is False
    assert res_u.manual_review is True
    assert account3.manual_review is True

    # 4. CLOSE succeeds, OPEN fails -> stays FLAT (CLOSE_ONLY_FLAT)
    account4, tracker4, sm4, ci4, oi4 = _setup(100.0)
    class _CloseOkOpenFailGateway:
        async def execute_intent(self, intent, position=None, current_price=None):
            if intent.is_close:
                return SimpleNamespace(success=True, status="FILLED", qty=100.0, price=10.2, timestamp_ms=1_700_000_060_000, order_id="c4")
            return SimpleNamespace(success=False, status="REJECTED", qty=0.0, price=0.0, message="INSUFFICIENT_MARGIN")

    res_f = asyncio.run(coordinator.execute_atomic_flip(
        gateway=_CloseOkOpenFailGateway(), account=account4, state_machine=sm4, tracker=tracker4,
        symbol="龙虾/USDT", close_intent=ci4, open_intent=oi4,
        current_price=10.2, taker_fee_rate=0.0005, leverage=5.0,
        candle_open_ms=1_700_000_060_000, persist=False,
    ))
    assert res_f.success is False
    assert res_f.stage == "CLOSE_ONLY_FLAT"
    assert sm4.current_position is None
    assert sm4.status == PositionStatus.NONE
    assert "龙虾/USDT" not in account4.positions


def test_net_roi_profit_lock_tiers_and_monotonic_floor():
    pos = {
        "side": "LONG",
        "entry_price": 100.0,
        "qty": 10.0,
        "leverage": 5.0,
        "entry_fee": 0.0,
        "extra": {},
    }
    # Peak +6% net ROE stays below the current +10% arming threshold.
    hit1, _, st1 = evaluate_net_roi_staged_profit_lock(pos, 101.4, side="LONG")
    assert hit1 is False
    assert st1["locked_roi_floor"] == pytest.approx(0.0)

    # Peak +13% net ROE arms the +5% floor.
    hit2, _, st2 = evaluate_net_roi_staged_profit_lock(pos, 102.8, side="LONG")
    assert hit2 is False
    assert st2["peak_net_roi"] >= 12.0
    assert st2["locked_roi_floor"] >= 5.0

    # Retrace through the floor on a confirmed close triggers PROFIT_LOCK.
    hit3, reason3, _ = evaluate_net_roi_staged_profit_lock(
        pos, 101.0, side="LONG", confirmation_price=101.0,
    )
    assert hit3 is True
    assert reason3 == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK"


def test_wave_id_persists_across_flat_and_reentry_state_roundtrip(tmp_path):
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    assert update_wave_direction(sm, "UPTREND") is True
    wave_1 = sm.wave_id
    assert wave_1.startswith("UPTREND_")
    sm.re_entry_count_in_wave = 2
    sm.position_uid = "uid-abc"

    # Brief FLAT must NOT reset wave_id or re_entry_count_in_wave
    assert update_wave_direction(sm, "FLAT") is True
    assert sm.wave_id == wave_1
    assert sm.re_entry_count_in_wave == 2

    # Save & restore from JSON preserves all new fields
    path = str(tmp_path / "sm.json")
    sm.save_to_file(path)
    restored = PositionStateMachine.load_from_file(path, symbol="龙虾/USDT")
    assert restored is not None
    assert restored.wave_id == wave_1
    assert restored.re_entry_count_in_wave == 2
    assert restored.position_uid == "uid-abc"


def test_market_data_quality_gate_rejects_nan_duplicate_ts_and_price_jump():
    from core.services.unified_execution_saga import validate_market_data_quality

    base_ts = 1_700_000_000_000
    rows = [
        {
            "timestamp": base_ts + i * 60_000,
            "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0,
            "atr": 0.5, "ma5": 100.0, "ma15": 100.0,
            "kc_middle": 100.0, "kc_upper": 101.0, "kc_lower": 99.0,
            "is_closed": True,
        }
        for i in range(16)
    ]
    df = pd.DataFrame(rows)
    ok, reason = validate_market_data_quality(df, 100.1)
    assert ok is True and reason == "DATA_QUALITY_OK"

    # Abnormal price jump (>15%)
    ok_jump, r_jump = validate_market_data_quality(df, 130.0)
    assert ok_jump is False and r_jump == "DATA_QUALITY_ABNORMAL_PRICE_JUMP"

    # Duplicate timestamp
    df_dup = df.copy()
    df_dup.at[df_dup.index[-1], "timestamp"] = df_dup.at[df_dup.index[-2], "timestamp"]
    ok_dup, r_dup = validate_market_data_quality(df_dup, 100.0)
    assert ok_dup is False and r_dup == "DATA_QUALITY_TIMESTAMP_DUPLICATE_OR_OUT_OF_ORDER"

    # NaN indicator
    df_nan = df.copy()
    df_nan.at[df_nan.index[-1], "atr"] = float("nan")
    ok_nan, r_nan = validate_market_data_quality(df_nan, 100.0)
    assert ok_nan is False and r_nan == "DATA_QUALITY_NAN_OR_INF:atr"


def test_stale_flags_self_heal_when_all_flat_and_consistent(tmp_path):
    """2026-11-29 回歸：三方皆無持倉但殘留 manual_review 旗標時，
    reconcile 必須自動清除旗標（self-heal），不得自我延續成永久死鎖。"""
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False)
    account = _empty_paper_account()
    account.save_state = lambda: None  # hermetic：不觸碰 data/paper_account.json
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm._state_filepath = str(tmp_path / "sm.json")  # hermetic：不觸碰 data/state_machine_*.json

    # 模擬生產卡死現場：手動開倉結算失敗 ➔ 三處都殘留旗標、但三方實際皆空倉
    account.manual_review = True
    account.reconciliation_required = True
    account.manual_review_reason = "THREE_WAY_PRESENCE_MISMATCH(account=True,state_machine=False,tracker=False)"
    sm.manual_review = True
    sm.reconciliation_required = True
    store.mark_manual_review(
        "龙虾/USDT",
        "THREE_WAY_PRESENCE_MISMATCH(account=True,state_machine=False,tracker=False)",
        reconciliation_required=True,
    )

    rep = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True
    )
    assert rep.reconciled is True
    assert rep.reconciliation_required is False
    assert rep.manual_review is False
    assert rep.reasons == []

    # 旗標必須在三個持久化來源都被清除
    assert account.manual_review is False
    assert account.reconciliation_required is False
    assert sm.manual_review is False
    assert sm.reconciliation_required is False
    cas = store.get_cas_state("龙虾/USDT")
    assert cas.get("manual_review") in (0, False, None)
    assert cas.get("reconciliation_required") in (0, False, None)
    assert not cas.get("manual_review_reason")

    # 重跑保持冪等：仍然 reconciled，不再重新 latch
    rep2 = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True
    )
    assert rep2.reconciled is True
    assert rep2.reasons == []


def test_stale_flags_do_not_mask_real_mismatch(tmp_path):
    """2026-11-29 回歸：殘留旗標存在但三方不一致時，仍必須 halt（不誤放行）。"""
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False)
    tracker.on_open(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        qty=10.0,
        open_fee=0.4,
        reason="OPEN_LONG",
        position_id="uid-orphan-heal",
        position_uid="uid-orphan-heal",
        trade_uid="uid-orphan-heal:OPEN",
    )
    account = _empty_paper_account()
    account.save_state = lambda: None  # hermetic：不觸碰 data/paper_account.json
    account.manual_review = True
    account.reconciliation_required = True
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm._state_filepath = str(tmp_path / "sm.json")  # hermetic：不觸碰 data/state_machine_*.json
    sm.manual_review = True
    sm.reconciliation_required = True
    store.mark_manual_review("龙虾/USDT", "PREEXISTING", reconciliation_required=True)

    rep = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True
    )
    assert rep.reconciled is False
    assert any("THREE_WAY_PRESENCE_MISMATCH" in r for r in rep.reasons)
    # 旗標持續 latch，且 tracker OPEN 記錄不被刪除
    assert account.manual_review is True
    assert sm.manual_review is True
    assert len(tracker.get_open_position_records("龙虾/USDT")) == 1


@pytest.mark.parametrize("block_repair", ["", "unresolved_tx", "other_review_reason"])
def test_stale_open_cas_repair_requires_verified_three_way_and_no_blockers(
    tmp_path, block_repair
):
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(
        log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False
    )
    account = _empty_paper_account()
    account.save_state = lambda: None
    account.manual_review = account.reconciliation_required = True
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm._state_filepath = str(tmp_path / "sm.json")
    live_uid = "uid-current-long"
    stale_uid = "uid-stale-short"
    mismatch = f"CAS_POSITION_MISMATCH(status=OPEN,uid={stale_uid},side=SHORT)"
    cas_review_reason = mismatch
    if block_repair == "other_review_reason":
        cas_review_reason = f"{mismatch}; OWNER_REVIEW_REQUIRED"
    store.update_cas_state(
        "龙虾/USDT", expected_revision=0, status="OPEN", position_uid=stale_uid,
        side="SHORT", manual_review=1, reconciliation_required=1,
        manual_review_reason=cas_review_reason,
    )
    account.manual_review_reason = mismatch
    sm.manual_review = sm.reconciliation_required = True
    sm.on_entry(
        side=Side.LONG,
        entry_price=100.0,
        qty=2.0,
        leverage=5.0,
        margin=40.0,
        timestamp_ms=1_700_000_000_000,
        extra={"position_id": live_uid, "position_uid": live_uid},
    )
    account.positions["龙虾/USDT"] = {
        "symbol": "龙虾/USDT",
        "side": "LONG",
        "qty": 2.0,
        "entry_price": 100.0,
        "leverage": 5.0,
        "margin": 40.0,
        "position_id": live_uid,
        "position_uid": live_uid,
    }
    tracker.on_open(
        symbol="龙虾/USDT",
        side="LONG",
        entry_price=100.0,
        qty=2.0,
        open_fee=0.1,
        reason="OPEN_LONG",
        position_id=live_uid,
        position_uid=live_uid,
        trade_uid=f"{live_uid}:OPEN",
    )
    if block_repair == "unresolved_tx":
        store.create_transaction(
            transaction_id="tx-unresolved-close",
            symbol="龙虾/USDT",
            position_uid=stale_uid,
            action="CLOSE_SHORT",
            stage="CLOSE_SUBMITTED",
        )

    report = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True,
    )
    cas = store.get_cas_state("龙虾/USDT")
    if block_repair:
        assert report.reconciled is False
        if block_repair == "unresolved_tx":
            assert any("UNRESOLVED_SAGA_TRANSACTIONS" in reason for reason in report.reasons)
        assert cas["position_uid"] == stale_uid
        assert cas["side"] == "SHORT"
        assert account.manual_review is True
    else:
        assert report.reconciled is True
        assert report.reasons == []
        assert cas["position_uid"] == live_uid
        assert cas["side"] == "LONG"
        assert cas["status"] == "OPEN"
        assert not cas["manual_review"]
        assert account.manual_review is False
        assert sm.manual_review is False


def test_confirmed_full_close_repairs_stale_open_cas(tmp_path):
    """A verified close record allows safe repair of a CAS row left OPEN."""
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False)
    account = _empty_paper_account()
    account.save_state = lambda: None
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    sm._state_filepath = str(tmp_path / "sm.json")
    uid = "uid-confirmed-close"
    mismatch = f"CAS_POSITION_MISMATCH(status=OPEN,uid={uid},side=LONG)"
    store.update_cas_state(
        "龙虾/USDT", expected_revision=0, status="OPEN", position_uid=uid,
        side="LONG", manual_review=1, reconciliation_required=1,
        manual_review_reason=mismatch,
    )
    account.manual_review = account.reconciliation_required = True
    account.manual_review_reason = mismatch
    tracker.on_open(
        symbol="龙虾/USDT", side="LONG", entry_price=100.0, qty=2.0,
        open_fee=0.1, reason="OPEN_LONG", position_id=uid, position_uid=uid,
        trade_uid=f"{uid}:OPEN",
    )
    tracker.on_realized_pnl(
        symbol="龙虾/USDT", side="LONG", entry_price=100.0, exit_price=110.0,
        qty=2.0, realized_pnl=20.0, close_fee=0.1, reason="TEST_CLOSE",
        extra={"action": "CLOSE_ALL"}, position_id=uid, position_uid=uid,
        trade_uid=f"{uid}:CLOSE", execution_status="CONFIRMED",
    )

    report = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True,
    )
    assert report.reconciled is True
    assert report.reasons == []
    assert store.get_cas_state("龙虾/USDT")["status"] == "NONE"
    assert store.get_cas_state("龙虾/USDT")["position_uid"] == ""
    assert account.manual_review is False
    assert sm.manual_review is False


def test_partial_close_does_not_repair_stale_open_cas(tmp_path):
    store = SQLiteExecutionStore(db_path=str(tmp_path / "trading.db"))
    tracker = PaperAccountTracker(log_file_path=str(tmp_path / "paper_trades.jsonl"), auto_resume=False)
    account = _empty_paper_account()
    sm = PositionStateMachine(symbol="龙虾/USDT", cooldown_bars_config=0)
    uid = "uid-partial-close"
    store.update_cas_state(
        "龙虾/USDT", expected_revision=0, status="OPEN", position_uid=uid, side="LONG",
    )
    tracker.on_realized_pnl(
        symbol="龙虾/USDT", side="LONG", entry_price=100.0, exit_price=110.0,
        qty=1.0, realized_pnl=10.0, reason="PARTIAL", extra={"action": "CLOSE_PARTIAL"},
        position_id=uid, position_uid=uid, trade_uid=f"{uid}:PARTIAL",
        execution_status="CONFIRMED",
    )
    report = reconcile_three_way_startup(
        "龙虾/USDT", account, sm, tracker, store=store, persist=True,
    )
    assert report.reconciled is False
    assert any("CAS_POSITION_MISMATCH" in reason for reason in report.reasons)
    assert store.get_cas_state("龙虾/USDT")["status"] == "OPEN"

