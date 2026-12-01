"""Persisted dry-run close coordinator for paper positions."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from types import SimpleNamespace

from core.gateway.order_gateway import OrderGateway, is_live_trading_allowed
from core.models.trading_types import IntentType, PositionStatus, Side, TradeIntent
from core.paper_account import PaperAccount
from core.services.symbol_runner import (
    _sync_step4_account_after_close,
    _validated_step4_close_fee,
    _validated_step4_close_fill,
)
from core.services.unified_execution_saga import (
    SQLiteExecutionStore,
    close_transaction_client_order_id,
    reconcile_three_way_startup,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OfflineCloseResult:
    completed: bool
    reason: str
    transaction_id: str = ""


class OfflineCloseCoordinator:
    """Run a simulated close without enabling or wiring live execution."""

    def __init__(self, store: SQLiteExecutionStore):
        self.store = store
        self.gateway = OrderGateway(exchange=None)

    async def close(
        self, *, account, state_machine, tracker, intent: TradeIntent, persist: bool = False,
    ) -> OfflineCloseResult:
        if is_live_trading_allowed() or self.gateway.exchange is not None:
            raise RuntimeError("OFFLINE_CLOSE_REQUIRES_DRY_RUN")
        if not isinstance(account, PaperAccount):
            raise ValueError("OFFLINE_CLOSE_REQUIRES_PAPER_ACCOUNT")
        position = state_machine.current_position
        if (
            position is None or state_machine.status != PositionStatus.OPEN
            or position.status != PositionStatus.OPEN or position.side not in (Side.LONG, Side.SHORT)
            or intent.intent_type != IntentType.CLOSE_ALL or intent.side != position.side
            or intent.symbol != position.symbol or intent.symbol != state_machine.symbol
            or not intent.reason or not math.isfinite(intent.price) or intent.price <= 0
            or not math.isfinite(position.qty) or position.qty <= 0
            or not math.isfinite(position.entry_price) or position.entry_price <= 0
        ):
            raise ValueError("INVALID_OFFLINE_CLOSE_INTENT_OR_POSITION")
        uid = str(state_machine.position_uid or "")
        extra_uid = str(position.extra.get("position_uid") or position.extra.get("position_id") or "")
        if not uid or uid != extra_uid:
            raise ValueError("OFFLINE_CLOSE_POSITION_ID_MISMATCH")
        if getattr(account, "pending_limit_orders", None):
            logger.warning("OFFLINE_CLOSE_BLOCKED symbol=%s reason=PENDING_ORDERS", intent.symbol)
            return OfflineCloseResult(False, "PENDING_ORDERS")
        report = reconcile_three_way_startup(
            intent.symbol, account, state_machine, tracker, store=self.store, persist=persist,
        )
        if not report.reconciled:
            return OfflineCloseResult(False, "RECONCILIATION_REQUIRED")
        records = tracker.get_open_position_records(intent.symbol)
        if len(records) != 1 or str(records[0].position_uid or records[0].position_id or "") != uid:
            logger.error("OFFLINE_CLOSE_BLOCKED symbol=%s reason=TRACKER_ID_MISMATCH", intent.symbol)
            return OfflineCloseResult(False, "TRACKER_ID_MISMATCH")
        claim = self.store.claim_close_transaction(
            symbol=intent.symbol, position_uid=uid, side=position.side.value, requested_qty=position.qty,
        )
        if claim is None:
            return OfflineCloseResult(False, "CLOSE_CLAIM_BLOCKED")
        transaction_id = claim["transaction_id"]
        client_id = close_transaction_client_order_id(transaction_id)
        claim = self.store.advance_transaction(
            transaction_id, expected_revision=claim["revision"], stage="CLOSE_SUBMITTED",
            result_meta={"client_order_id": client_id, "mode": "OFFLINE_DRY_RUN"},
        )
        try:
            state_machine.on_close_initiated()
            if persist:
                state_machine.save()
            result = await self.gateway.execute_intent(
                intent, position=position, current_price=intent.price,
            )
            if not result.is_dry_run:
                raise ValueError("OFFLINE_CLOSE_NON_DRY_RUN_RESULT")
            quantity, price = _validated_step4_close_fill(result, position)
            fee = _validated_step4_close_fee(result, quantity, price)
            claim = self.store.advance_transaction(
                transaction_id, expected_revision=claim["revision"], stage="CLOSE_CONFIRMED",
                filled_qty=quantity, remaining_qty=0, avg_price=price,
                result_meta={
                    "client_order_id": client_id, "order_id": result.order_id,
                    "mode": "OFFLINE_DRY_RUN",
                },
            )
            cas = self.store.get_cas_state(intent.symbol)
            if (
                cas["status"] != "OPEN" or cas["position_uid"] != uid
                or cas["side"] != position.side.value
                or cas["manual_review"] or cas["reconciliation_required"]
            ):
                raise RuntimeError("OFFLINE_CLOSE_STATE_CHANGED_AFTER_SUBMISSION")
            pnl = (price - position.entry_price) * quantity
            if position.side == Side.SHORT:
                pnl = -pnl
            tracker.on_realized_pnl(
                symbol=intent.symbol, side=position.side.value, entry_price=position.entry_price,
                exit_price=price, qty=quantity, realized_pnl=pnl, reason=intent.reason,
                close_fee=fee, position_id=uid, position_uid=uid,
                trade_uid=f"{uid}:CLOSE", transaction_id=transaction_id,
                extra={"action": "CLOSE_ALL", "mode": "OFFLINE_DRY_RUN"},
            )
            if not _sync_step4_account_after_close(
                SimpleNamespace(account=account), tracker, intent.symbol, uid,
                position.side.value, persist=persist,
            ):
                raise RuntimeError("OFFLINE_ACCOUNT_SYNC_UNCONFIRMED")
            state_machine.on_close_completed(
                realized_pnl=pnl, timestamp_ms=result.timestamp_ms,
                reason=intent.reason, exit_price=price,
            )
            state_machine.position_uid = ""
            if persist:
                state_machine.save()
            cas = self.store.get_cas_state(intent.symbol)
            if (
                cas["status"] != "OPEN" or cas["position_uid"] != uid
                or cas["side"] != position.side.value
                or cas["manual_review"] or cas["reconciliation_required"]
            ):
                raise RuntimeError("OFFLINE_CLOSE_STATE_CHANGED_DURING_SETTLEMENT")
            self.store.update_cas_state(
                intent.symbol, expected_revision=cas["revision"], status="CLOSED",
                position_uid="", side="", last_exit_reason=intent.reason,
            )
            self.store.advance_transaction(
                transaction_id, expected_revision=claim["revision"], stage="COMPLETED",
                result_meta={
                    "client_order_id": client_id, "order_id": result.order_id,
                    "mode": "OFFLINE_DRY_RUN",
                },
            )
        except Exception as exc:
            logger.exception("OFFLINE_CLOSE_RECONCILIATION_REQUIRED symbol=%s", intent.symbol)
            account.manual_review = account.reconciliation_required = True
            state_machine.manual_review = state_machine.reconciliation_required = True
            current = self.store.get_transaction(transaction_id)
            if current is not None:
                self.store.advance_transaction(
                    transaction_id, expected_revision=current["revision"],
                    stage="CLOSE_SUBMITTED_UNKNOWN",
                    result_meta={
                        "client_order_id": client_id, "error": repr(exc),
                        "mode": "OFFLINE_DRY_RUN",
                    },
                )
            self.store.mark_manual_review(intent.symbol, "OFFLINE_CLOSE_RECONCILIATION_REQUIRED")
            return OfflineCloseResult(False, "RECONCILIATION_REQUIRED", transaction_id)
        return OfflineCloseResult(True, "OFFLINE_DRY_RUN_COMPLETED", transaction_id)
