"""Live entries and indicator refresh; held exits use the 5M+15M dual timeframe policy."""
import copy
import asyncio
import math
import time
import logging
import hashlib
import json
import os
import uuid
import pandas as pd
from typing import Any, Optional, Dict, Tuple
from core.services.strategies.strict_state_machine import StrictStateMachineStrategy, PositionState
from core.gates.meme_shared_protection_gate import MemeSharedProtectionGate
from core.config import TAKER_FEE_RATE
from core.gates.trend_holding_immunity_and_exit_gate import TrendHoldingAndExitManager
from core.services.candle_data import log_entry_gate
from core.symbol_aliases import to_binance_usdm_symbol

logger = logging.getLogger("uvicorn.error")

# PaperAccountTracker persists prices to 6 decimals and quantities to 4.
_STEP4_LEDGER_PRICE_ROUNDING_TOLERANCE = 0.5e-6
_STEP4_LEDGER_QTY_ROUNDING_TOLERANCE = 0.5e-4


def _clear_lobster_entry_progress(engine: Any, symbol: str) -> None:
    """Clear stale in-progress reservations after a confirmed close or rejected entry."""
    from core.symbol_aliases import is_lobster_symbol, to_canonical_display_symbol
    if not is_lobster_symbol(symbol):
        return
    canonical = to_canonical_display_symbol(symbol)
    account = getattr(engine, "account", None)
    for owner in (engine, account):
        if owner is None:
            continue
        for name in ("_paper_entry_in_progress", "_step4_entry_in_progress"):
            flags = getattr(owner, name, None)
            if isinstance(flags, set):
                flags.discard(canonical)


def _lobster_same_bar_exit_lock(symbol: str, state_machine: Any, bar_open_ms: Any) -> bool:
    """Return true only when Lobster is still on the exact 1m candle that closed."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if not lobster_5m_policy_enabled(symbol) or bar_open_ms is None:
        return False
    try:
        last_exit = int(getattr(state_machine, "last_exit_candle_ts", 0) or 0)
        current_bar = int(bar_open_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    if last_exit <= 0 or current_bar <= 0:
        return False
    if last_exit < 1_000_000_000_000:
        last_exit *= 1000
    return last_exit == current_bar


def _lobster_confirmed_opposite_htf_reversal(
    symbol: str, state_machine: Any, frame: Any, side: Any, bar_open_ms: Any,
) -> bool:
    """Allow a fresh opposite entry to bypass ordinary post-close cooldowns.

    The 1m candle lock remains mandatory. The bypass is Lobster-only and needs
    a newly confirmed opposite 15m EMA20 + 5m KC regime, plus a fresh 1m intent.
    Circuit breakers and consecutive-loss limits are never bypassed.
    """
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol) or side is None or bar_open_ms is None:
        return False
    status = str(getattr(getattr(state_machine, "status", None), "value", "") or "").upper()
    if status == "CIRCUIT_BREAKER":
        return False
    try:
        losses = int(getattr(state_machine, "consecutive_losses", 0) or 0)
        max_losses = int(getattr(state_machine, "max_consecutive_losses", 2) or 2)
        last_exit_bar = int(getattr(state_machine, "last_exit_candle_ts", 0) or 0)
        current_bar = int(bar_open_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    if losses >= max_losses or current_bar <= 0 or last_exit_bar <= 0:
        return False
    if last_exit_bar < 1_000_000_000_000:
        last_exit_bar *= 1000
    if current_bar <= last_exit_bar:
        return False

    last_side = str(getattr(getattr(state_machine, "last_closed_side", None), "value",
                            getattr(state_machine, "last_closed_side", None)) or "").upper()
    target_side = str(getattr(side, "value", side) or "").upper()
    if last_side not in ("LONG", "SHORT") or target_side not in ("LONG", "SHORT") or target_side == last_side:
        return False

    attrs = getattr(frame, "attrs", {})
    if not isinstance(attrs, dict):
        return False
    try:
        from core.gates.htf_regime_gate import classify_htf_three_state
        regime, _, _ = classify_htf_three_state(
            attrs.get("df_15m"), attrs.get("df_5m"), frame, symbol=symbol,
        )
    except Exception:
        return False
    return regime == ("BULLISH" if target_side == "LONG" else "BEARISH")


def _sync_step4_account_after_close(
    engine: Any,
    tracker: Any,
    symbol: str,
    position_id: str,
    side: str,
    *,
    persist: bool,
) -> bool:
    """Remove the confirmed closed Step 4 position from PaperAccount."""
    from core.paper_account import PaperAccount
    from core.symbol_aliases import to_canonical_display_symbol

    account = getattr(engine, "account", None)
    if not isinstance(account, PaperAccount):
        return False
    if not position_id:
        logger.error(
            "STEP4_ACCOUNT_CLOSE_SYNC_BLOCKED symbol=%s reason=MISSING_POSITION_ID",
            symbol,
        )
        return False

    canon_symbol = to_canonical_display_symbol(symbol)
    matching_keys = []
    for key, position in list(getattr(account, "positions", {}).items()):
        if not isinstance(position, dict):
            continue
        if to_canonical_display_symbol(str(position.get("symbol") or key)) != canon_symbol:
            continue
        account_position_id = str(
            position.get("position_uid") or position.get("position_id") or ""
        )
        if account_position_id != position_id:
            continue
        matching_keys.append(key)

    if not matching_keys:
        return False

    for key in matching_keys:
        account.positions.pop(key, None)

    position_meta = getattr(account, "position_meta", None)
    if isinstance(position_meta, dict):
        for key, meta in list(position_meta.items()):
            if to_canonical_display_symbol(str(key)) != canon_symbol:
                continue
            meta_position_id = str(
                (meta or {}).get("position_uid") or (meta or {}).get("position_id") or ""
            ) if isinstance(meta, dict) else ""
            if meta_position_id == position_id:
                position_meta.pop(key, None)

    remaining_margins = sum(
        float(position.get("margin", 0.0) or 0.0)
        for position in account.positions.values()
        if isinstance(position, dict)
    )
    tracker_balance = float(getattr(tracker, "current_balance", account.balance))
    account.balance = max(0.0, tracker_balance - remaining_margins)
    account.available_balance = account.get_available_balance()
    if hasattr(account, "realized_pnl"):
        account.realized_pnl = tracker_balance - float(
            getattr(tracker, "initial_balance", tracker_balance)
        )
    if isinstance(getattr(account, "last_closed_at", None), dict):
        account.last_closed_at[symbol] = time.time()
    if isinstance(getattr(account, "last_closed_side", None), dict):
        account.last_closed_side[symbol] = side.upper()
    if persist:
        account.save_state()

    logger.info(
        "✅ [STEP4_ACCOUNT_CLOSE_SYNC] symbol=%s side=%s position_id=%s",
        symbol, side.upper(), position_id or "-",
    )
    return True


def _validated_step4_close_fill(result: Any, position: Any) -> Tuple[float, float]:
    try:
        quantity = float(result.filled_qty)
        requested = float(result.requested_qty)
        price = float(result.price)
        position_qty = float(position.qty)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("CLOSE_FILL_DATA_MISSING") from exc
    if (
        not getattr(result, "success", False)
        or str(getattr(result, "status", "")).upper() != "FILLED"
        or not str(getattr(result, "order_id", "") or "")
        or not all(math.isfinite(value) and value > 0 for value in (quantity, requested, price, position_qty))
        or not math.isclose(quantity, requested, rel_tol=1e-8, abs_tol=1e-12)
        or not math.isclose(quantity, position_qty, rel_tol=1e-8, abs_tol=1e-12)
    ):
        raise ValueError("CLOSE_FILL_DATA_UNCONFIRMED")
    return quantity, price


def _validated_step4_close_fee(result: Any, quantity: float, price: float) -> float:
    if getattr(result, "is_dry_run", False):
        fee = quantity * price * TAKER_FEE_RATE
        if not math.isfinite(fee) or fee < 0:
            raise ValueError("CLOSE_FEE_UNCONFIRMED")
        return fee
    response = getattr(result, "raw_response", None)
    if not isinstance(response, dict):
        raise ValueError("CLOSE_FEE_UNCONFIRMED")
    fees = response.get("fees")
    if not isinstance(fees, list) or not fees:
        fees = [response.get("fee")]
    total = 0.0
    for fee in fees:
        if not isinstance(fee, dict) or str(fee.get("currency") or "").upper() != "USDT":
            raise ValueError("CLOSE_FEE_UNCONFIRMED")
        try:
            amount = float(fee["cost"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("CLOSE_FEE_UNCONFIRMED") from exc
        if not math.isfinite(amount) or amount < 0:
            raise ValueError("CLOSE_FEE_UNCONFIRMED")
        total += amount
    if not math.isfinite(total):
        raise ValueError("CLOSE_FEE_UNCONFIRMED")
    return total


# 全域單一策略實例
strict_strategy = StrictStateMachineStrategy()
try:
    from core.services.exits.htf_only_exit import log_position_exit_policy_startup
    log_position_exit_policy_startup()
except Exception:
    pass


def _heal_stale_step4_position(
    state_machine: Any, tracker: Any, engine: Any, symbol: str, persist: bool,
) -> bool:
    """Self-heal a stale Step 4 SM OPEN position when all other ledgers agree absent.

    Fail-Closed：只有當 Step 4 狀態機仍持有 active 持倉、但 PaperAccount 與
    tracker 對該幣種皆無 open 紀錄（例如手動平倉後殘留、或平倉途中崩潰殘留）
    時才修復，避免三方對帳永遠 halt 在 THREE_WAY_PRESENCE_MISMATCH。

    若仍存在 open ledger 紀錄（舊版手動平倉殘留），則不修復，保留 reconcile
    halt + manual review 路徑，避免誤關仍開放的倉位。
    """
    sm = state_machine
    cur = getattr(sm, "current_position", None)
    if cur is None:
        return False
    status_value = getattr(sm, "status", None)
    status = str(getattr(status_value, "value", status_value) or "").upper()
    if status not in ("OPEN", "CLOSING"):
        return False

    account = getattr(engine, "account", None)
    positions = getattr(account, "positions", None) if account is not None else None
    if not isinstance(positions, dict):
        positions = {}
    try:
        from core.symbol_aliases import to_canonical_display_symbol
        canon_symbol = to_canonical_display_symbol(symbol)
    except Exception:
        return False
    for key, pos in positions.items():
        if not isinstance(pos, dict):
            continue
        try:
            pos_canon = to_canonical_display_symbol(str(pos.get("symbol") or key))
        except Exception:
            continue
        if pos_canon == canon_symbol:
            return False

    if tracker is None:
        return False
    try:
        open_records = tracker.get_open_position_records(symbol)
        if not open_records:
            open_records = [
                record for record in tracker.get_open_position_records()
                if to_canonical_display_symbol(
                    str(getattr(record, "symbol", "") or "")
                ) == canon_symbol
            ]
        if open_records:
            # 仍有 open ledger 紀錄：不自動修復，維持 reconcile halt 語義（安全）。
            return False
    except Exception:
        return False

    extra = getattr(cur, "extra", None) or {}
    position_id = str(extra.get("position_id") or extra.get("position_uid") or "")
    closed_record = None
    if position_id:
        try:
            closed_record = tracker.get_closed_position_record(position_id)
        except Exception:
            closed_record = None
    if closed_record is not None:
        sm.on_close_completed(
            realized_pnl=float(getattr(closed_record, "realized_pnl", 0.0) or 0.0),
            timestamp_ms=int(getattr(closed_record, "timestamp", 0) or 0) or None,
            reason=str(getattr(closed_record, "reason", "") or "STALE_POSITION_HEAL"),
            exit_price=float(getattr(closed_record, "exit_price", 0.0) or 0.0),
        )
    else:
        sm.on_close_completed(realized_pnl=0.0, reason="STALE_POSITION_HEAL")
    sm.position_uid = ""
    sm.manual_review = False
    sm.reconciliation_required = False
    if persist:
        try:
            sm.save()
        except Exception:
            pass
    logger.info(
        "🧹 [STEP4_STALE_POSITION_HEAL] symbol=%s position_id=%s — 狀態機殘留持倉與"
        "帳戶／帳務三方不一致（另兩方皆無持倉），已自我修復為平倉",
        symbol, position_id or "-",
    )
    return True


def _restore_step4_position_from_matching_ledgers(
    state_machine: Any, tracker: Any, engine: Any, symbol: str, persist: bool,
) -> bool:
    """Restore a missing Step 4 snapshot only from a matching account + OPEN ledger.

    This runs before startup reconciliation. It deliberately requires the same
    durable position UID, side, quantity, and entry price in PaperAccount and
    the confirmed tracker snapshot; otherwise startup remains fail-closed.
    """
    from core.models.trading_types import PositionSnapshot, PositionStatus
    from core.paper_account import PaperAccount
    from core.symbol_aliases import to_canonical_display_symbol

    account = getattr(engine, "account", None)
    if not isinstance(account, PaperAccount) or tracker is None:
        return False
    if getattr(state_machine, "current_position", None) is not None:
        return False
    status = str(getattr(getattr(state_machine, "status", None), "value", "") or "").upper()
    if status not in ("", PositionStatus.NONE.value):
        return False

    canon = to_canonical_display_symbol(symbol)
    account_positions = [
        item for key, item in getattr(account, "positions", {}).items()
        if isinstance(item, dict)
        and to_canonical_display_symbol(str(item.get("symbol") or key)) == canon
        and abs(float(item.get("qty", item.get("amount", 0.0)) or 0.0)) > 0.0
    ]
    if len(account_positions) != 1:
        return False
    position = account_positions[0]
    account_uid = str(
        position.get("position_uid") or position.get("position_id")
        or position.get("position_uuid") or ""
    )
    side = str(position.get("side") or "").upper()
    try:
        quantity = abs(float(position.get("qty", position.get("amount", 0.0)) or 0.0))
        entry_price = float(position.get("entry_price") or position.get("avgPrice") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        not account_uid or side not in ("LONG", "SHORT")
        or not math.isfinite(quantity) or quantity <= 0.0
        or not math.isfinite(entry_price) or entry_price <= 0.0
    ):
        return False

    try:
        open_records = tracker.get_open_position_records(symbol)
        if not open_records:
            open_records = [
                record for record in tracker.get_open_position_records()
                if to_canonical_display_symbol(str(getattr(record, "symbol", "") or "")) == canon
            ]
    except Exception:
        return False
    if len(open_records) != 1:
        return False
    record = open_records[0]
    record_uid = str(getattr(record, "position_uid", None) or getattr(record, "position_id", None) or "")
    record_extra = getattr(record, "extra", None)
    if not isinstance(record_extra, dict):
        return False
    snapshot_data = record_extra.get("position_snapshot")
    if (
        str(getattr(record, "record_type", "")).upper() != "OPEN"
        or str(getattr(record, "execution_status", "CONFIRMED")).upper() != "CONFIRMED"
        or record_uid != account_uid
        or str(getattr(record, "side", "")).upper() != side
        or not isinstance(snapshot_data, dict)
        or tracker.get_closed_position_record(account_uid) is not None
    ):
        return False
    try:
        snapshot = PositionSnapshot.from_dict(snapshot_data)
        snapshot_uid = str(
            (snapshot.extra or {}).get("position_uid")
            or (snapshot.extra or {}).get("position_id") or ""
        )
        if (
            not snapshot.is_active
            or to_canonical_display_symbol(snapshot.symbol) != canon
            or snapshot_uid != account_uid
            or snapshot.side.value != side
            or not math.isclose(snapshot.qty, quantity, rel_tol=1e-8, abs_tol=1e-8)
            or not math.isclose(snapshot.entry_price, entry_price, rel_tol=1e-8, abs_tol=1e-10)
            or not math.isclose(float(record.qty), quantity, rel_tol=1e-8, abs_tol=_STEP4_LEDGER_QTY_ROUNDING_TOLERANCE)
            or not math.isclose(float(record.entry_price), entry_price, rel_tol=1e-8, abs_tol=_STEP4_LEDGER_PRICE_ROUNDING_TOLERANCE)
        ):
            return False
    except (TypeError, ValueError, OverflowError, KeyError, AttributeError):
        return False

    state_machine.current_position = snapshot
    state_machine.status = PositionStatus.OPEN
    state_machine.position_uid = account_uid
    state_machine.entry_ts = snapshot.open_timestamp_ms / 1000.0
    state_machine.last_entry_candle_ts = float(
        (snapshot.extra or {}).get("entry_candle_open_time_ms") or 0.0
    )
    if persist:
        state_machine.save()
    logger.warning(
        "✅ [STEP4_POSITION_RESTORED_FROM_MATCHING_LEDGERS] symbol=%s side=%s uid=%s qty=%.8f",
        symbol, side, account_uid, quantity,
    )
    return True


def _repair_step4_account_open_timestamp(
    state_machine: Any, account: Any, symbol: str, persist: bool,
) -> bool:
    """Restore a missing PaperAccount fill time from its matching Step4 UID."""
    from core.paper_account import PaperAccount
    from core.symbol_aliases import to_canonical_display_symbol

    if not isinstance(account, PaperAccount):
        return False
    snapshot = getattr(state_machine, "current_position", None)
    if snapshot is None or not getattr(snapshot, "is_active", False):
        return False
    extra = getattr(snapshot, "extra", None)
    extra = extra if isinstance(extra, dict) else {}
    snapshot_uid = str(
        getattr(state_machine, "position_uid", "")
        or extra.get("position_uid") or extra.get("position_id") or ""
    )
    if not snapshot_uid:
        return False

    canonical = to_canonical_display_symbol(symbol)
    matches = [
        (key, position)
        for key, position in getattr(account, "positions", {}).items()
        if isinstance(position, dict)
        and to_canonical_display_symbol(str(position.get("symbol") or key)) == canonical
    ]
    if len(matches) != 1:
        return False
    account_key, position = matches[0]
    account_uid = str(
        position.get("position_uid") or position.get("position_id")
        or position.get("position_uuid") or ""
    )
    try:
        qty = abs(float(position.get("qty", position.get("amount", 0.0)) or 0.0))
        entry_price = float(position.get("entry_price") or 0.0)
        snapshot_qty = abs(float(snapshot.qty))
        snapshot_entry = float(snapshot.entry_price)
        open_ms = float(snapshot.open_timestamp_ms)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return False
    if (
        account_uid != snapshot_uid
        or str(position.get("side") or "").upper()
        != str(getattr(snapshot.side, "value", snapshot.side) or "").upper()
        or not all(math.isfinite(value) and value > 0 for value in (
            qty, entry_price, snapshot_qty, snapshot_entry, open_ms,
        ))
        or not math.isclose(qty, snapshot_qty, rel_tol=1e-8, abs_tol=1e-8)
        or not math.isclose(entry_price, snapshot_entry, rel_tol=1e-8, abs_tol=1e-10)
    ):
        return False

    position_open = position.get("open_timestamp")
    position_open_ms = position.get("open_timestamp_ms")
    if position_open_ms is None and position_open is not None:
        try:
            position_open_ms = float(position_open) * 1000.0
        except (TypeError, ValueError, OverflowError):
            position_open_ms = None
    if position_open_ms is not None:
        try:
            existing_ms = float(position_open_ms)
        except (TypeError, ValueError, OverflowError):
            existing_ms = 0.0
        if math.isfinite(existing_ms) and existing_ms > 0:
            if math.isclose(existing_ms, open_ms, rel_tol=0, abs_tol=1000):
                return False
            logger.error(
                "STEP4_ACCOUNT_OPEN_TIME_MISMATCH symbol=%s uid=%s account_ms=%s state_ms=%s",
                symbol, snapshot_uid, existing_ms, open_ms,
            )
            return False

    timestamp_ms = int(open_ms)
    position["open_timestamp_ms"] = timestamp_ms
    position["open_timestamp"] = timestamp_ms / 1000.0
    metadata = getattr(account, "position_meta", None)
    if isinstance(metadata, dict):
        metadata_key = account_key if account_key in metadata else symbol
        item = metadata.get(metadata_key)
        if not isinstance(item, dict):
            item = {}
            metadata[metadata_key] = item
        item.update({
            "position_uid": snapshot_uid,
            "position_id": snapshot_uid,
            "open_timestamp_ms": timestamp_ms,
            "open_timestamp": timestamp_ms / 1000.0,
        })
    if persist:
        account.save_state()
    logger.warning(
        "STEP4_ACCOUNT_OPEN_TIME_RESTORED symbol=%s uid=%s open_ms=%s",
        symbol, snapshot_uid, timestamp_ms,
    )
    return True


def _heal_stale_step4_account_position(
    state_machine: Any,
    tracker: Any,
    engine: Any,
    symbol: str,
    persist: bool,
) -> bool:
    """Clear a stale PaperAccount position only when its matching close is confirmed."""
    from core.models.trading_types import PositionStatus
    from core.paper_account import PaperAccount
    from core.symbol_aliases import to_canonical_display_symbol

    account = getattr(engine, "account", None)
    if not isinstance(account, PaperAccount):
        return False
    if getattr(state_machine, "current_position", None) is not None:
        return False
    status = str(getattr(getattr(state_machine, "status", None), "value", "") or "").upper()
    if status not in ("", PositionStatus.NONE.value):
        return False
    if tracker is None:
        return False

    canon_symbol = to_canonical_display_symbol(symbol)
    try:
        open_records = tracker.get_open_position_records(symbol)
        if not open_records:
            open_records = [
                record for record in tracker.get_open_position_records()
                if to_canonical_display_symbol(str(getattr(record, "symbol", "") or "")) == canon_symbol
            ]
    except Exception:
        return False
    if open_records:
        return False

    stale_positions = []
    for key, position in getattr(account, "positions", {}).items():
        if not isinstance(position, dict):
            continue
        if to_canonical_display_symbol(str(position.get("symbol") or key)) != canon_symbol:
            continue
        position_id = str(position.get("position_uid") or position.get("position_id") or "")
        if not position_id:
            return False
        try:
            close_record = tracker.get_closed_position_record(position_id)
        except Exception:
            close_record = None
        if (
            close_record is None
            or str(getattr(close_record, "record_type", "") or "").upper() != "CLOSE"
            or str(getattr(close_record, "side", "") or "").upper()
            != str(position.get("side") or "").upper()
        ):
            return False
        stale_positions.append((position_id, str(position.get("side") or "")))

    if not stale_positions:
        return False

    healed = False
    for position_id, side in stale_positions:
        healed = _sync_step4_account_after_close(
            engine, tracker, symbol, position_id, side, persist=persist,
        ) or healed
    if healed:
        logger.warning(
            "🧹 [STEP4_STALE_ACCOUNT_POSITION_HEAL] symbol=%s close ledger confirms flat",
            symbol,
        )
    return healed


def _reconcile_step4_ledger_state(
    state_machine: Any, tracker: Any, symbol: str, persist: bool,
) -> bool:
    """Reconcile a durable Step 4 tracker event with its state-machine snapshot."""
    from core.models.trading_types import PositionSnapshot, PositionStatus

    position = state_machine.current_position
    position_id = str((position.extra or {}).get("position_id") or "") if position else ""
    if position_id:
        closed_record = tracker.get_closed_position_record(position_id)
        if closed_record is not None:
            state_machine.on_close_completed(
                realized_pnl=closed_record.realized_pnl,
                timestamp_ms=closed_record.timestamp,
                reason=closed_record.reason,
                exit_price=closed_record.exit_price,
            )
            if persist:
                state_machine.save()
            return True

    open_records = tracker.get_open_position_records(symbol)
    if position is not None:
        matching_records = [
            record for record in open_records if record.position_id == position_id
        ]
        if open_records and not matching_records:
            raise RuntimeError(
                f"Cannot adopt Step 4 position for {symbol}: ledger contains another open position"
            )
        if matching_records:
            record = matching_records[0]
            record_snapshot = record.extra.get("position_snapshot")
            record_side = (
                str(record_snapshot.get("side") or "").upper()
                if isinstance(record_snapshot, dict) else record.side
            )
            record_entry = (
                float(record_snapshot.get("entry_price") or 0.0)
                if isinstance(record_snapshot, dict) else record.entry_price
            )
            if (
                record_side != position.side.value
                or not math.isclose(
                    record_entry,
                    position.entry_price,
                    rel_tol=1e-5,
                    abs_tol=_STEP4_LEDGER_PRICE_ROUNDING_TOLERANCE,
                )
            ):
                raise RuntimeError(
                    f"Cannot adopt Step 4 position for {symbol}: open ledger does not match state"
                )
        if open_records and not matching_records:
            raise RuntimeError(
                f"Step 4 ledger/state mismatch for {symbol}: "
                f"state position_id={position_id!r}, ledger has a different open position"
            )
        if matching_records:
            latest_record = matching_records[0]
            is_partial_close = (
                latest_record.record_type == "CLOSE"
                and str(latest_record.extra.get("action", "")).upper() == "CLOSE_PARTIAL"
            )
            snapshot_data = (
                latest_record.extra.get("position_snapshot")
                if is_partial_close else None
            )
            if isinstance(snapshot_data, dict):
                restored = PositionSnapshot.from_dict(snapshot_data)
                if (
                    restored.symbol != symbol
                    or not restored.is_active
                    or restored.side != position.side
                    or restored.entry_price != position.entry_price
                ):
                    raise RuntimeError(
                        f"Step 4 ledger/state mismatch for {symbol}: "
                        "position snapshot conflicts with the open ledger record"
                    )
                state_machine.current_position = restored
                state_machine.status = PositionStatus.OPEN
                if persist:
                    state_machine.save()
        return False
    if not open_records:
        return False
    if len(open_records) != 1:
        raise RuntimeError(
            f"Step 4 ledger has {len(open_records)} open positions for {symbol}; refusing new entries"
        )

    record = open_records[0]
    snapshot_data = record.extra.get("position_snapshot")
    if not isinstance(snapshot_data, dict):
        raise RuntimeError(
            f"Step 4 OPEN ledger record {record.trade_uid!r} has no position snapshot"
        )
    restored = PositionSnapshot.from_dict(snapshot_data)
    if restored.symbol != symbol or not restored.is_active:
        raise RuntimeError(
            f"Step 4 OPEN ledger record {record.trade_uid!r} has invalid position data"
        )
    state_machine.current_position = restored
    state_machine.status = PositionStatus.OPEN
    state_machine.entry_ts = restored.open_timestamp_ms / 1000.0
    state_machine.last_entry_candle_ts = float(
        (restored.extra or {}).get("entry_candle_open_time_ms") or 0.0
    )
    if persist:
        state_machine.save()
    return False


def _sync_confirmed_wait_position(
    state_machine: Any,
    tracker: Any,
    engine: Any,
    symbol: str,
    *,
    trigger_id: Optional[str] = None,
    persist: bool = True,
) -> bool:
    """Recover a WAIT fill only when its durable claim exactly proves the account position."""
    from core.config import TAKER_FEE_RATE
    from core.models.paper_account_tracker import PaperAccountTracker
    from core.models.trading_types import PositionStatus, PositionSnapshot, Side
    from core.paper_account import PaperAccount
    from core.symbol_aliases import to_canonical_display_symbol

    account = getattr(engine, "account", None)
    authority = getattr(engine, "wait_entry_authority", None)
    if account is None or authority is None or tracker is None:
        return False

    canonical = to_canonical_display_symbol(symbol)
    matching_positions = [
        position
        for key, position in getattr(account, "positions", {}).items()
        if isinstance(position, dict)
        and to_canonical_display_symbol(str(position.get("symbol") or key)) == canonical
    ]
    if len(matching_positions) != 1:
        return False
    position = matching_positions[0]
    position_trigger = str(position.get("entry_authority_claim_id") or "")
    if not position_trigger or (trigger_id is not None and position_trigger != trigger_id):
        return False

    claim = authority.claim_snapshot(position_trigger)
    claim_authority = str(claim.get("authority") or "WAIT").upper() if isinstance(claim, dict) else ""
    if (
        not isinstance(claim, dict)
        or claim.get("status") != "CONSUMED"
        or not claim.get("remaining_reconciled")
        or str(position.get("entry_authority") or "").upper() != claim_authority
        or claim_authority not in {"WAIT", "KC2BAR"}
    ):
        return False

    if not isinstance(account, PaperAccount):
        # Exchange accounts do not use the paper tracker/state-machine ledger.
        # A reconciled, consumed claim plus the matching live position is the
        # completion boundary for their WAIT submission.
        try:
            quantity = float(position.get("qty") or 0.0)
            filled_quantity = float(claim.get("filled_qty") or 0.0)
        except (TypeError, ValueError, OverflowError):
            return False
        return bool(
            str(claim.get("symbol") or "") == canonical
            and str(position.get("side") or "").upper()
            == str(claim.get("side") or "").upper()
            and position.get("position_uuid")
            == authority.position_uuid_for_trigger(position_trigger)
            and position.get("entry_client_order_id")
            == claim.get("client_order_id")
            and math.isfinite(quantity)
            and quantity > 0
            and math.isclose(
                quantity, filled_quantity, rel_tol=1e-8, abs_tol=1e-10,
            )
        )

    expected_uid = authority.position_uuid_for_trigger(position_trigger)
    side = str(position.get("side") or "").upper()
    try:
        quantity = float(position.get("qty") or 0.0)
        entry_price = float(position.get("entry_price") or 0.0)
        claim_quantity = float(claim.get("filled_qty") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        str(claim.get("symbol") or "") != canonical
        or side != str(claim.get("side") or "").upper()
        or claim.get("position_uuid") != expected_uid
        or position.get("position_uuid") != expected_uid
        or position.get("entry_client_order_id") != claim.get("client_order_id")
        or not math.isfinite(quantity)
        or not math.isfinite(entry_price)
        or quantity <= 0
        or entry_price <= 0
        or not math.isclose(quantity, claim_quantity, rel_tol=1e-8, abs_tol=1e-10)
    ):
        return False

    position_id = expected_uid
    if tracker.get_closed_position_record(position_id) is not None:
        return False
    open_records = tracker.get_open_position_records(symbol)
    if not open_records:
        open_records = [
            record
            for record in tracker.get_open_position_records()
            if to_canonical_display_symbol(str(getattr(record, "symbol", "") or "")) == canonical
        ]
    if len(open_records) > 1:
        return False
    if open_records:
        record = open_records[0]
        if (
            str(record.position_id or "") != position_id
            or str(record.side or "").upper() != side
            or not math.isclose(float(record.qty), quantity, rel_tol=1e-8, abs_tol=1e-10)
            or not math.isclose(float(record.entry_price), entry_price, rel_tol=1e-8, abs_tol=1e-10)
        ):
            return False

    current = getattr(state_machine, "current_position", None)
    current_uid = str(
        getattr(state_machine, "position_uid", "")
        or ((getattr(current, "extra", None) or {}).get("position_uid") if current else "")
        or ((getattr(current, "extra", None) or {}).get("position_id") if current else "")
        or ""
    )
    if current is not None and current_uid != position_id:
        return False

    try:
        opened_at = float(position.get("open_timestamp") or 0.0)
        opened_ms = int(opened_at * 1000 if opened_at < 1e11 else opened_at)
        live_bar_ms = int(claim.get("live_bar_id") or opened_ms)
        leverage = float(position.get("leverage") or 5.0)
        margin = float(position.get("margin") or (quantity * entry_price / max(leverage, 1.0)))
        mark_price = float(position.get("mark_price") or entry_price)
        unrealized = float(position.get("unrealized_pnl") or 0.0)
        stop_loss = float(position.get("sl") or 0.0)
        take_profit = float(position.get("tp") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return False

    extra = {
        **position,
        "position_id": position_id,
        "position_uid": position_id,
        "entry_candle_open_time_ms": live_bar_ms,
        "entry_reason": str(position.get("reason") or "WAIT_CONFIRMED_ENTRY"),
    }
    snapshot_data = {
        "symbol": symbol,
        "side": side,
        "status": PositionStatus.OPEN.value,
        "entry_price": entry_price,
        "qty": quantity,
        "leverage": leverage,
        "margin": margin,
        "mark_price": mark_price,
        "unrealized_pnl": unrealized,
        "open_timestamp_ms": opened_ms,
        "stop_loss_price": stop_loss or None,
        "take_profit_price": take_profit,
        "extra": extra,
    }

    if not open_records:
        tracker.on_open(
            symbol=symbol,
            side=side,
            entry_price=entry_price,
            qty=quantity,
            open_fee=quantity * entry_price * TAKER_FEE_RATE,
            reason=str(position.get("reason") or "WAIT_CONFIRMED_ENTRY"),
            extra={
                "entry_authority": claim_authority,
                "entry_authority_claim_id": position_trigger,
                "position_snapshot": snapshot_data,
                "recovered_from_confirmed_wait_claim": True,
            },
            position_id=position_id,
            position_uid=position_id,
            trade_uid=f"{position_id}:OPEN",
            transaction_id=str(position.get("entry_client_order_id") or position_trigger),
        )

    if current is None:
        state_machine.on_entry(
            side=Side(side),
            entry_price=entry_price,
            qty=quantity,
            leverage=leverage,
            margin=margin,
            stop_loss_price=stop_loss or None,
            take_profit_price=take_profit,
            timestamp_ms=opened_ms,
            extra=extra,
        )
    else:
        state_machine.status = PositionStatus.OPEN
        state_machine.current_position.status = PositionStatus.OPEN
    state_machine.position_uid = position_id
    state_machine.last_entry_candle_ts = float(live_bar_ms)
    position["position_id"] = position_id
    position["position_uid"] = position_id
    if persist:
        state_machine.save()
        account.save_state()
    logger.warning(
        "✅ [WAIT_POSITION_LEDGER_SYNC] symbol=%s side=%s position_uid=%s recovered=%s",
        symbol,
        side,
        position_id,
        not bool(open_records),
    )
    return True


def _ensure_step4_position_identity(
    state_machine: Any, tracker: Any, symbol: str, persist: bool,
) -> None:
    """Adopt a legacy/manual active position into the idempotent Step 4 ledger."""
    from core.models.trading_types import PositionStatus
    from core.services.paper_dual_trend_policy import position_entry_candle_open_time_ms

    position = state_machine.current_position
    if position is None:
        return
    if state_machine.status != PositionStatus.OPEN:
        raise RuntimeError(
            f"Cannot reconcile Step 4 position identity for {symbol}: "
            f"state is {state_machine.status}"
        )

    extra = position.extra if isinstance(position.extra, dict) else {}
    position.extra = extra
    position_id = str(extra.get("position_id") or "")
    open_records = tracker.get_open_position_records(symbol)
    if not position_id and len(open_records) > 1:
        raise RuntimeError(
            f"Cannot adopt Step 4 position for {symbol}: multiple open ledger records"
        )
    if not position_id and open_records:
        record = open_records[0]
        record_snapshot = record.extra.get("position_snapshot")
        record_qty = (
            float(record_snapshot.get("qty", 0.0))
            if isinstance(record_snapshot, dict) else record.qty
        )
        if (
            record.side != position.side.value
            or not math.isclose(
                record.entry_price,
                position.entry_price,
                rel_tol=1e-5,
                abs_tol=_STEP4_LEDGER_PRICE_ROUNDING_TOLERANCE,
            )
            or not math.isclose(
                record_qty,
                position.qty,
                rel_tol=1e-5,
                abs_tol=_STEP4_LEDGER_QTY_ROUNDING_TOLERANCE,
            )
        ):
            raise RuntimeError(
                f"Cannot adopt Step 4 position for {symbol}: open ledger does not match state"
            )
        position_id = str(record.position_id or "")

    if not position_id:
        position_id = hashlib.sha256(
            f"{symbol}|{position.side.value}|{position.open_timestamp_ms}|"
            f"{position.entry_price:.12g}|{position.qty:.12g}".encode()
        ).hexdigest()

    if tracker.get_closed_position_record(position_id) is not None:
        return
    matching_records = [
        record for record in open_records if record.position_id == position_id
    ]
    entry_bar_ms = position_entry_candle_open_time_ms(position)
    if entry_bar_ms is None:
        opened = float(position.open_timestamp_ms or time.time() * 1000)
        opened_ms = int(opened * 1000.0 if opened < 1e11 else opened)
        entry_bar_ms = opened_ms // 60_000 * 60_000
    metadata_changed = False
    if extra.get("position_id") != position_id:
        extra["position_id"] = position_id
        metadata_changed = True
    if extra.get("entry_candle_open_time_ms") != entry_bar_ms:
        extra["entry_candle_open_time_ms"] = entry_bar_ms
        metadata_changed = True
    if not extra.get("initial_margin"):
        extra["initial_margin"] = position.entry_price * position.qty / max(position.leverage, 1.0)
        metadata_changed = True
    if not matching_records:
        snapshot = position.to_dict()
        tracker.on_open(
            symbol=symbol,
            side=position.side.value,
            entry_price=position.entry_price,
            qty=position.qty,
            open_fee=0.0,
            reason="ADOPTED_EXISTING_POSITION",
            extra={"position_snapshot": snapshot, "adopted": True},
            position_id=position_id,
            trade_uid=f"{position_id}:ADOPTED_OPEN",
        )
        metadata_changed = True
    if persist and metadata_changed:
        state_machine.save()


async def execute_step4_live_waterfall_exit(
    engine: Any, symbol: str, quote: float, quote_ms: Optional[float] = None,
) -> bool:
    """Apply Step 4 hard stops and waterfall exits to each authoritative live tick."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol):
        return False

    from core.models.trading_types import (
        IntentType, PositionStatus, Side, TradeIntent,
    )
    from core.services.exits.abnormal_candle_exit import live_adverse_waterfall_evidence
    from core.services.trade_execution_guard import get_symbol_exec_guard
    from core.symbol_aliases import to_canonical_display_symbol

    canonical = to_canonical_display_symbol(symbol)
    state_machines = getattr(engine, "_step4_state_machines", None)
    if not isinstance(state_machines, dict):
        return False
    matching = [
        (key, state_machine)
        for key, state_machine in state_machines.items()
        if to_canonical_display_symbol(str(key)) == canonical
    ]
    if len(matching) != 1:
        return False
    state_key, state_machine = matching[0]
    position = getattr(state_machine, "current_position", None)
    if (
        position is None
        or state_machine.status != PositionStatus.OPEN
        or not position.is_active
        or not math.isfinite(quote)
        or quote <= 0
    ):
        return False

    now_ms = float(quote_ms) if quote_ms is not None else time.time() * 1000.0
    bar_ms = int(now_ms // 60_000) * 60_000
    persist = bool(getattr(engine, "persist_state", True))
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    lobster_policy = lobster_5m_policy_enabled(symbol)
    if not lobster_policy:
        from core.services.exits.tick_hard_stop import _compute_net_roe
        position_extra = position.extra if isinstance(position.extra, dict) else {}
        position.extra = position_extra
        current_net_roe = _compute_net_roe(
            position.side.value,
            float(position.entry_price),
            float(quote),
            float(getattr(position, "leverage", 5.0) or 5.0),
        )
        if current_net_roe > float(position_extra.get("peak_net_roe", 0.0) or 0.0):
            position_extra["peak_net_roe"] = current_net_roe
            if persist:
                state_machine.save()
    frames = getattr(engine, "_channel_exit_frames", {})
    frame = frames.get(canonical) if isinstance(frames, dict) else None
    if frame is None and isinstance(frames, dict):
        frame = frames.get(symbol)
    if frame is None and isinstance(frames, dict):
        frame = frames.get(state_key)
    execution_price = float(quote)
    tick_exit = False
    tick_details = {}
    evidence = None
    close_reason = "EXIT_BY_EXTREME_WATERFALL"
    if lobster_policy:
        from core.config import PAPER_TRADING, SLIPPAGE_PCT
        from core.gateway.order_gateway import is_live_trading_allowed
        from core.symbol_aliases import to_binance_usdm_symbol

        side_key = "bids" if position.side == Side.LONG else "asks"
        books = getattr(engine, "_channel_executable_quotes", {})
        book_quote = books.get(symbol) if isinstance(books, dict) else None
        if not isinstance(book_quote, dict):
            book_quote = books.get(state_key) if isinstance(books, dict) else None
        if is_live_trading_allowed():
            exchange = getattr(engine, "execution_exchange", None) or getattr(engine, "exchange", None)
            try:
                book_quote = await exchange.fetch_order_book(
                    to_binance_usdm_symbol(symbol), limit=20,
                )
            except Exception as exc:
                logger.error("LOBSTER_EXECUTABLE_BOOK_UNAVAILABLE symbol=%s error=%s", symbol, exc)
                return False
        elif PAPER_TRADING and not isinstance(book_quote, dict):
            adverse_pct = max(0.0, float(SLIPPAGE_PCT))
            book_quote = {
                "bids": [[float(quote) * (1.0 - adverse_pct), float(position.qty)]],
                "asks": [[float(quote) * (1.0 + adverse_pct), float(position.qty)]],
                "timestamp": now_ms,
                "simulated": True,
            }
        try:
            book_ts = float(book_quote.get("timestamp") or now_ms)
            if book_ts < 1e11:
                book_ts *= 1000.0
            levels = book_quote.get(side_key) or []
            if now_ms - book_ts > 5_000 or book_ts - now_ms > 1_000 or not levels:
                raise ValueError("STALE_OR_EMPTY_EXECUTABLE_BOOK")
            available_qty = sum(float(level[1]) for level in levels if len(level) >= 2)
            if available_qty + max(1e-12, float(position.qty) * 1e-8) < float(position.qty):
                raise ValueError("INSUFFICIENT_EXECUTABLE_BOOK_DEPTH")
            execution_price = float(levels[0][0])
            if not math.isfinite(execution_price) or execution_price <= 0:
                raise ValueError("INVALID_EXECUTABLE_BOOK_PRICE")
        except (AttributeError, TypeError, ValueError, IndexError, OverflowError) as exc:
            logger.error("LOBSTER_EXECUTABLE_BOOK_INVALID symbol=%s error=%s", symbol, exc)
            return False

        frame_5m = getattr(engine, "_macro_trend_frame_5m", {})
        frame_5m = frame_5m.get(symbol) if isinstance(frame_5m, dict) else None
        from core.services.lobster_5m_policy import evaluate_lobster_independent_exit_risk
        risk_reason, data_problem, risk_details = evaluate_lobster_independent_exit_risk(
            position, frame, frame_5m, execution_price,
        )
        if isinstance(risk_details.get("state"), dict):
            position_extra = position.extra if isinstance(position.extra, dict) else {}
            position.extra = position_extra
            position_extra.update(risk_details["state"])
            if persist:
                state_machine.save()
        if data_problem:
            logger.error("LOBSTER_RISK_EVIDENCE_INVALID symbol=%s reason=%s", symbol, data_problem)
            return False
        if not risk_reason:
            return False
        evidence = risk_details
        close_reason = risk_reason
        tick_exit = True
        tick_details = risk_details
    elif isinstance(frame, pd.DataFrame) and not frame.empty:
        live_frame = frame.copy()
        last = live_frame.iloc[-1]
        try:
            last_stamp = float(last.get("timestamp") or 0.0)
            opening = float(last.get("open"))
            high = max(float(last.get("high")), float(quote))
            low = min(float(last.get("low")), float(quote))
        except (TypeError, ValueError, OverflowError):
            last_stamp = 0.0
            opening = high = low = float("nan")
        try:
            middle = float(last.get("kc_middle"))
        except (TypeError, ValueError, OverflowError):
            middle = float("nan")
        if not math.isfinite(middle) or middle <= 0:
            previous = live_frame.iloc[-2] if len(live_frame) >= 2 else None
            if previous is not None and bool(previous.get("is_closed", False)):
                try:
                    previous_middle = float(previous.get("kc_middle"))
                except (TypeError, ValueError, OverflowError):
                    previous_middle = float("nan")
                if math.isfinite(previous_middle) and previous_middle > 0:
                    middle = previous_middle
        if last_stamp == bar_ms and math.isfinite(opening):
            index = live_frame.index[-1]
            live_frame.at[index, "high"] = high
            live_frame.at[index, "low"] = low
            live_frame.at[index, "close"] = float(quote)
            live_frame.at[index, "is_closed"] = False
            live_frame.attrs.update(getattr(frame, "attrs", {}) or {})
            live_frame.attrs["timeframe_ms"] = 60_000
            live_frame.attrs["snapshot_ms"] = now_ms
            if math.isfinite(middle):
                live_frame.attrs["live_kc_middle"] = middle
                live_frame.attrs["live_kc_middle_bar_timestamp"] = float(bar_ms)
            evidence = live_adverse_waterfall_evidence(
                position.to_dict(), live_frame, quote, now_ms=now_ms,
            )

    if evidence is None:
        return False

    account = getattr(engine, "account", None)
    close_in_progress = getattr(engine, "_step4_close_in_progress", None)
    if not isinstance(close_in_progress, set):
        close_in_progress = engine._step4_close_in_progress = set()
    if account is not None:
        account._step4_close_in_progress = close_in_progress
    close_key = canonical
    if close_key in close_in_progress:
        return False

    tracker = getattr(engine, "_paper_tracker", None)
    if tracker is None:
        from core.models.paper_account_tracker import PaperAccountTracker
        tracker = engine._paper_tracker = PaperAccountTracker(auto_resume=True)
    if account is not None:
        account._paper_tracker = tracker
    _ensure_step4_position_identity(state_machine, tracker, str(state_key), persist)
    position_id = str(
        (position.extra or {}).get("position_uid")
        or (position.extra or {}).get("position_id")
        or ""
    )

    gateway = getattr(engine, "_step4_order_gateway", None)
    if gateway is None:
        from core.gateway.order_gateway import OrderGateway
        exchange = getattr(engine, "execution_exchange", None) or getattr(engine, "exchange", None)
        gateway = engine._step4_order_gateway = OrderGateway(exchange=exchange)
    side = position.side
    if not lobster_policy:
        close_reason = "EXIT_BY_EXTREME_WATERFALL"
    close_indicators = {"waterfall_evidence": evidence}
    intent = TradeIntent(
        intent_type=IntentType.CLOSE_ALL,
        symbol=str(state_key),
        side=side,
        price=execution_price,
        close_ratio=1.0,
        reason=close_reason,
        indicators=close_indicators,
    )

    from core.paper_account import PaperAccount
    if isinstance(account, PaperAccount) and persist:
        from core.config import PAPER_TRADING
        from core.gateway.order_gateway import is_live_trading_allowed
        from core.services.offline_close_coordinator import OfflineCloseCoordinator
        from core.services.unified_execution_saga import SQLiteExecutionStore

        if not PAPER_TRADING or is_live_trading_allowed():
            logger.error("OFFLINE_STEP4_CLOSE_BLOCKED symbol=%s reason=NOT_PAPER_DRY_RUN", symbol)
            return False
        coordinator = getattr(engine, "_offline_close_coordinator", None)
        store = getattr(engine, "_sqlite_exec_store", None)
        try:
            if store is None:
                store = engine._sqlite_exec_store = SQLiteExecutionStore()
            if coordinator is None:
                coordinator = engine._offline_close_coordinator = OfflineCloseCoordinator(store)
            if not isinstance(coordinator, OfflineCloseCoordinator):
                raise TypeError("INVALID_OFFLINE_CLOSE_COORDINATOR")
            if state_machine.position_uid and state_machine.position_uid != position_id:
                raise ValueError("STEP4_POSITION_UID_MISMATCH")
            state_machine.position_uid = position_id
            close_in_progress.add(close_key)
            result = await coordinator.close(
                account=account, state_machine=state_machine, tracker=tracker,
                intent=intent, persist=True,
            )
        except Exception:
            account.manual_review = account.reconciliation_required = True
            state_machine.manual_review = state_machine.reconciliation_required = True
            logger.exception("OFFLINE_STEP4_CLOSE_OUTCOME_UNKNOWN symbol=%s", symbol)
            raise
        finally:
            if not getattr(account, "reconciliation_required", False):
                close_in_progress.discard(close_key)
        if not result.completed:
            logger.warning("OFFLINE_STEP4_CLOSE_BLOCKED symbol=%s reason=%s", symbol, result.reason)
            return False
        state_machine.last_exit_candle_ts = bar_ms
        state_machine.last_exit_5m_bar_ms = bar_ms // 300_000 * 300_000
        state_machine._last_exit_was_waterfall = evidence is not None
        if evidence is not None:
            state_machine._waterfall_bar_ms = bar_ms
        try:
            state_machine.save()
        except Exception:
            account.manual_review = account.reconciliation_required = True
            state_machine.manual_review = state_machine.reconciliation_required = True
            try:
                store.mark_manual_review(str(state_key), "STEP4_EXIT_STATE_PERSIST_FAILED")
            except Exception:
                logger.exception("OFFLINE_STEP4_EXIT_REVIEW_PERSIST_FAILED symbol=%s", symbol)
            logger.exception("OFFLINE_STEP4_EXIT_STATE_PERSIST_FAILED symbol=%s", symbol)
        get_symbol_exec_guard(engine, str(state_key)).record_close(position.side.value)
        logger.info("OFFLINE_STEP4_CLOSE_COMPLETED symbol=%s reason=%s", symbol, close_reason)
        return True

    close_in_progress.add(close_key)
    state_machine.on_close_initiated()
    result = await gateway.execute_intent(
        intent, position=position, current_price=execution_price,
    )
    if not result.success:
        if _order_result_requires_reconciliation(result):
            _mark_execution_reconciliation_required(
                state_machine, account, str(state_key), result, persist,
            )
        else:
            state_machine.status = PositionStatus.OPEN
            position.status = PositionStatus.OPEN
            close_in_progress.discard(close_key)
        logger.error(
            "STEP4_LIVE_WATERFALL_CLOSE_FAILED symbol=%s side=%s reason=%s",
            state_key, side.value, result.message,
        )
        return False

    realized_pnl = (
        (execution_price - position.entry_price) * position.qty
        if side == Side.LONG
        else (position.entry_price - execution_price) * position.qty
    )
    close_fee = position.qty * execution_price * TAKER_FEE_RATE
    tracker.on_realized_pnl(
        symbol=str(state_key),
        side=side.value,
        entry_price=position.entry_price,
        exit_price=execution_price,
        qty=position.qty,
        realized_pnl=realized_pnl,
        reason=close_reason,
        extra={
            "action": "CLOSE_ALL",
            "live_waterfall": evidence is not None,
            "waterfall_evidence": evidence,
            "quote_timestamp_ms": int(now_ms),
            "open_timestamp_ms": position.open_timestamp_ms,
        },
        close_fee=close_fee,
        position_id=position_id,
        position_uid=position_id,
        trade_uid=f"{position_id}:CLOSE" if position_id else None,
    )
    state_machine.on_close_completed(
        realized_pnl=realized_pnl,
        timestamp_ms=int(now_ms),
        reason=close_reason,
        exit_price=execution_price,
    )
    state_machine.position_uid = ""
    state_machine.take_profit_reason = "NONE"
    state_machine.last_exit_candle_ts = bar_ms
    state_machine.last_exit_5m_bar_ms = bar_ms // 300_000 * 300_000
    state_machine._last_exit_was_waterfall = evidence is not None
    if evidence is not None:
        state_machine._waterfall_bar_ms = bar_ms
    elif tick_exit:
        state_machine.cooldown_remaining_bars = max(
            3, int(180 / 60),
        )
    get_symbol_exec_guard(engine, str(state_key)).record_close(side.value)
    account_synced = _sync_step4_account_after_close(
        engine, tracker, str(state_key), position_id, side.value, persist=persist,
    )
    from core.paper_account import PaperAccount
    if isinstance(account, PaperAccount) and not account_synced:
        logger.critical(
            "STEP4_LIVE_WATERFALL_ACCOUNT_SYNC_FAILED symbol=%s position_id=%s",
            state_key, position_id or "-",
        )
    if persist:
        state_machine.save()
    close_in_progress.discard(close_key)
    if evidence is not None:
        logger.critical(
            "STEP4_LIVE_WATERFALL_CLOSED symbol=%s side=%s price=%.8f body=%.8f "
            "threshold=%.8f position_id=%s",
            state_key, side.value, execution_price,
            float(evidence.get("body", 0.0) or 0.0),
            float(evidence.get("threshold", 0.0) or 0.0), position_id or "-",
        )
    else:
        logger.warning(
            "STEP4_LIVE_TICK_STOP_CLOSED symbol=%s side=%s reason=%s "
            "price=%.8f current_net_roe=%.4f position_id=%s",
            state_key, side.value, close_reason, quote,
            float(tick_details.get("current_net_roe", 0.0) or 0.0),
            position_id or "-",
        )
    return True


def _update_step4_net_lock(
    state_machine: Any, position: Any, frame: Any, quote: float, persist: bool,
) -> Optional[str]:
    from core.services.paper_dual_trend_policy import paper_staged_profit_lock

    snapshot = position.to_dict()
    reason = paper_staged_profit_lock(snapshot, frame, current_price=quote)
    snapshot_extra = snapshot.get("extra")
    if not isinstance(snapshot_extra, dict):
        return reason
    state_keys = (
        "initial_margin", "entry_fee", "peak_net_roi", "locked_roi_floor",
        "net_roi_locked_floor", "current_net_roi", "current_net_pnl",
        "net_roi_profit_lock_state",
    )
    updated = False
    for key in state_keys:
        if key in snapshot_extra and position.extra.get(key) != snapshot_extra[key]:
            position.extra[key] = snapshot_extra[key]
            updated = True
    if updated and persist:
        state_machine.save()
    return reason


def _update_step4_turbo_peak_trailing(
    state_machine: Any, position: Any, frame: Any, quote: float,
    symbol: str, account: Any, persist: bool,
) -> Optional[dict[str, Any]]:
    from core.services.exits.turbo_peak_trailing import update_turbo_peak_trailing

    extra = getattr(position, "extra", None)
    previous_state = copy.deepcopy(extra.get("turbo_peak_trailing")) if isinstance(extra, dict) else None
    evidence = update_turbo_peak_trailing(position, quote, frame=frame)
    current_state = extra.get("turbo_peak_trailing") if isinstance(extra, dict) else None
    if current_state != previous_state and persist:
        state_machine.save()
    if not evidence:
        return None

    if evidence.get("newly_triggered"):
        from core.services.order_audit_trail import OrderAuditTrail

        logger.warning(
            "TURBO_PEAK_TRAILING_EXIT symbol=%s side=%s entry_price=%.10g "
            "peak_price=%.10g exit_price=%.10g drawdown_pct=%.4f",
            symbol, evidence["side"], evidence["entry_price"],
            evidence["peak_price"], evidence["exit_price"], evidence["drawdown_pct"],
        )
        OrderAuditTrail.record_exit_trigger(
            symbol=symbol,
            side=evidence["side"],
            reason=evidence["reason"],
            position_uid=evidence["position_uid"],
            data=evidence,
            account=account,
        )
    return evidence


def _lobster_5m_position_policy_intent(
    engine: Any, symbol: str, position: Any, frame: Any, quote: float,
    current_intent: Any, persist: bool, state_machine: Any = None,
    quote_timestamp: Any = None, amount_usdt: float = 0.0,
) -> tuple[bool, Any]:
    """Drive LOBSTER entries from 5m EMA7 and aligned closed 3m/1m KC."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if not lobster_5m_policy_enabled(symbol):
        return False, current_intent

    from core.models.trading_types import IntentType, Side, TradeIntent
    attrs = getattr(frame, "attrs", {}) or {}
    account = getattr(engine, "account", None)
    frame_3m = attrs.get("df_3m") if isinstance(attrs, dict) else None
    if frame_3m is None:
        for owner in (account, engine):
            cached = getattr(owner, "_macro_trend_frame_3m", {}) if owner is not None else {}
            if isinstance(cached, dict) and cached.get(symbol) is not None:
                frame_3m = cached[symbol]
                break
    frame_5m = attrs.get("df_5m") if isinstance(attrs, dict) else None
    if frame_5m is None:
        cached = getattr(account, "_macro_trend_frame_5m", {}) if account is not None else {}
        if isinstance(cached, dict):
            frame_5m = cached.get(symbol)
    frame_15m = attrs.get("df_15m") if isinstance(attrs, dict) else None
    if frame_15m is None:
        cached = getattr(account, "_macro_trend_frame_15m", {}) if account is not None else {}
        if isinstance(cached, dict):
            frame_15m = cached.get(symbol)
    if isinstance(attrs, dict):
        if frame_3m is not None:
            attrs["df_3m"] = frame_3m
        if frame_5m is not None:
            attrs["df_5m"] = frame_5m
        if frame_15m is not None:
            attrs["df_15m"] = frame_15m

    if position is None or not position.is_active:
        from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry
        from core.services.candle_data import closed_entry_candles

        closed_1m = closed_entry_candles(frame)
        side, entry_reason, entry_evidence = evaluate_lobster_3m1m_entry(
            frame, frame_3m, quote, quote_timestamp=quote_timestamp,
            frame_5m=frame_5m,
            last_entry_5m_bar_ms=(
                getattr(state_machine, "last_lobster_5m_entry_bar_ms", 0)
                if state_machine is not None else 0
            ),
            symbol=symbol,
        )
        if side is None:
            from core.services.candle_data import log_entry_gate

            diagnostic_reason = (
                entry_reason
                if str(entry_reason).startswith(("WAIT_", "BLOCKED_"))
                else f"BLOCKED_{entry_reason}"
            )
            signal_bar = entry_evidence.get("candle_bar_id")
            if not signal_bar and not closed_1m.empty:
                signal_bar = closed_1m.iloc[-1].get("timestamp")
            log_entry_gate(
                engine, symbol, "NONE", "SIGNAL", diagnostic_reason,
                signal_bar,
                gate="LOBSTER_5M_ENTRY",
                reason_code=entry_reason,
                entry_details=entry_evidence,
            )
            return True, TradeIntent(
                IntentType.NONE, symbol=symbol, reason=diagnostic_reason,
                indicators={"lobster_5m_entry_state": entry_evidence},
            )
        if state_machine is not None and not closed_1m.empty:
            from core.services.post_exit_reentry_guard import (
                lobster_post_exit_reentry_problem,
            )

            post_exit_problem = lobster_post_exit_reentry_problem(
                state_machine,
                frame,
                signal_bar_ms=closed_1m.iloc[-1].get("timestamp"),
                now_ms=quote_timestamp,
                target_side=side,
            )
            if post_exit_problem:
                from core.services.candle_data import log_entry_gate

                log_entry_gate(
                    engine, symbol, side, "SIGNAL",
                    post_exit_problem,
                    closed_1m.iloc[-1].get("timestamp"),
                    gate="LOBSTER_POST_EXIT_COOLDOWN",
                )
                return True, TradeIntent(
                    IntentType.NONE, symbol=symbol,
                    reason=post_exit_problem,
                )
        if side == "LONG":
            from core.services.entry_firewall import evaluate_lobster_long_entry_firewall
            from core.services.candle_data import log_entry_gate

            fw_ok, fw_reason, fw_details = evaluate_lobster_long_entry_firewall(
                account,
                symbol,
                frame,
                quote,
                frame_3m=frame_3m,
                state_machine=state_machine,
                wait_authority=getattr(engine, "wait_entry_authority", None),
                now_ms=quote_timestamp,
            )
            if not fw_ok:
                signal_bar = entry_evidence.get("candle_bar_id")
                if not signal_bar and not closed_1m.empty:
                    signal_bar = closed_1m.iloc[-1].get("timestamp")
                log_entry_gate(
                    engine, symbol, "LONG", "SIGNAL", str(fw_reason),
                    signal_bar,
                    gate="LOBSTER_LONG_FIREWALL",
                    reason_code=str(fw_reason),
                    entry_details=fw_details,
                )
                return True, TradeIntent(
                    IntentType.NONE, symbol=symbol, reason=str(fw_reason),
                    indicators={"lobster_5m_entry_state": {**entry_evidence, **fw_details}},
                )
        side_enum = Side(side)
        bar_id = int(entry_evidence.get("candle_bar_id") or 0)
        from core.services.entry_firewall import final_entry_gate
        from core.services.candle_data import closed_entry_candles as _closed_fw_candles

        _fw_closed_1m = _closed_fw_candles(frame)
        _fw_closed_3m = _closed_fw_candles(frame_3m) if frame_3m is not None else None
        _fw_closed_5m = _closed_fw_candles(frame_5m) if frame_5m is not None else None
        _fw_open_orders = len(getattr(account, "open_orders", {}) or {}) if account is not None else 0
        _fw_live_bar_open_ms = bar_id + 60_000 if bar_id > 0 else 0
        _fw_ok, _fw_code, _fw_zh, _fw_det = final_entry_gate(
            side,
            _fw_closed_1m,
            _fw_closed_3m,
            float(quote),
            closed_5m=_fw_closed_5m,
            has_active_position=bool(position is not None and getattr(position, "is_active", False)),
            open_orders_count=_fw_open_orders,
            current_bar_open_ms=_fw_live_bar_open_ms,
            last_entry_1m_bar_ms=int(getattr(state_machine, "last_entry_1m_bar_ms", 0) or 0) if state_machine is not None else 0,
            now_ms=quote_timestamp,
        )
        if not _fw_ok:
            from core.services.candle_data import log_entry_gate

            log_entry_gate(
                engine, symbol, side, "SIGNAL", _fw_code,
                bar_id,
                gate="LOBSTER_SYMMETRIC_FIREWALL",
                reason_code=_fw_code,
                entry_details={**_fw_det, "zh_label": _fw_zh},
            )
            return True, TradeIntent(
                IntentType.NONE,
                symbol=symbol,
                reason=_fw_code,
                indicators={"lobster_firewall_zh": _fw_zh, "lobster_firewall_details": _fw_det},
            )
        is_early_entry = str(entry_evidence.get("entry_mode") or "") == "EARLY_ENTRY"
        size_ratio = float(entry_evidence.get("size_ratio") or 1.0) if is_early_entry else 1.0
        effective_amount_usdt = float(amount_usdt) * size_ratio
        extra_payload = {
            "entry_type": "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE",
            "entry_authority": "LOBSTER_5M_EMA7_3M1M_KC_MIDLINE",
            "lobster_entry_layer": (
                "EARLY_ENTRY" if is_early_entry
                else str(entry_evidence.get("entry_layer") or "TREND").upper()
            ),
            "lobster_5m_state_entry": {
                **entry_evidence, "valid": True,
            },
            "lobster_3m1m_state_entry": {
                **entry_evidence, "valid": True,
            },
            "lobster_entry_5m_bar_open_ms": int(
                entry_evidence.get("entry_5m_bar_open_ms") or 0
            ),
            "last_lobster_5m_entry_bar_ms": int(
                getattr(state_machine, "last_lobster_5m_entry_bar_ms", 0) or 0
            ),
            "closed_bar_timestamp": bar_id,
            "channel_confirmation_bar_id": bar_id,
            "raw_df": frame,
            "frame_3m": frame_3m,
            "frame_5m": frame_5m,
            "quote_timestamp": quote_timestamp,
        }
        if is_early_entry:
            extra_payload.update({
                "entry_mode": "EARLY_ENTRY",
                "early_entry_size_ratio": size_ratio,
                "early_entry_ignition_high": float(entry_evidence.get("ignition_high") or 0.0),
                "early_entry_ignition_low": float(entry_evidence.get("ignition_low") or 0.0),
                "early_entry_bar_ms": int(entry_evidence.get("entry_bar_ms") or bar_id),
                "early_entry_upgraded": False,
            })
        return True, TradeIntent(
            intent_type=(
                IntentType.OPEN_LONG if side_enum == Side.LONG
                else IntentType.OPEN_SHORT
            ),
            symbol=symbol,
            side=side_enum,
            price=float(quote),
            amount_usdt=effective_amount_usdt,
            reason=entry_reason,
            indicators={"lobster_5m_entry_state": entry_evidence},
            extra=extra_payload,
        )

    from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
    from core.services.lobster_5m_policy import (
        evaluate_lobster_early_entry_exit_risk,
        evaluate_lobster_early_entry_upgrade,
    )

    side = str(position.side.value)
    price = float(quote)

    # 重啟後既有持久化 EARLY_ENTRY 持倉：嚴格停損與升級監控立即生效，不受跳過 live bar 影響
    early_sl_reason, early_sl_details = evaluate_lobster_early_entry_exit_risk(
        position, frame, price,
    )
    if early_sl_reason:
        return True, TradeIntent(
            intent_type=(
                IntentType.CLOSE_LONG if position.side == Side.LONG
                else IntentType.CLOSE_SHORT
            ),
            symbol=symbol,
            side=position.side,
            price=price,
            reason=early_sl_reason,
            extra={"early_entry_sl_details": early_sl_details, "close_ratio": 1.0},
        )

    up_ok, up_reason, up_details = evaluate_lobster_early_entry_upgrade(
        position,
        frame,
        frame_5m,
        price,
        quote_timestamp=quote_timestamp or attrs.get("snapshot_ms"),
    )
    if up_ok:
        pos_extra = position.extra if isinstance(position.extra, dict) else {}
        position.extra = pos_extra
        pos_extra["entry_mode"] = "TREND_HOLD"
        pos_extra["early_entry_upgraded"] = True
        pos_extra["early_entry_upgrade_reason"] = up_reason
        pos_extra["early_entry_addon_size_ratio"] = float(up_details.get("add_size_ratio") or 0.0)
        if up_details.get("addon_deferred_reason"):
            pos_extra["early_entry_addon_deferred_reason"] = up_details["addon_deferred_reason"]
        if callable(persist):
            persist()
    from core.services.exits.lobster_three_layer_exit import evaluate_lobster_three_layer_exit

    if frame_3m is None and hasattr(engine, "data_pipeline") and hasattr(engine.data_pipeline, "get_frame"):
        try:
            frame_3m = engine.data_pipeline.get_frame(symbol, "3m")
        except Exception:
            frame_3m = None
    if frame_5m is None:
        cached = getattr(account, "_macro_trend_frame_5m", {}) if account is not None else {}
        if isinstance(cached, dict):
            frame_5m = cached.get(symbol)
    exit_reason, close_ratio, exit_details = evaluate_lobster_three_layer_exit(
        frame, position, price, frame_3m=frame_3m, frame_5m=frame_5m,
        frame_15m=frame_15m,
        now_ms=quote_timestamp or attrs.get("snapshot_ms"),
    )
    from core.services.lobster_kc_exit_monitor import (
        LOBSTER_EXIT_STATE_KEY,
        LOBSTER_LIVE_EXIT_STATE_KEY,
    )
    position_extra = position.extra if isinstance(position.extra, dict) else {}
    position.extra = position_extra
    monitor_state = position_extra.get(LOBSTER_EXIT_STATE_KEY)
    live_state = position_extra.get(LOBSTER_LIVE_EXIT_STATE_KEY)
    if isinstance(monitor_state, dict) and isinstance(live_state, dict):
        monitor_state[LOBSTER_LIVE_EXIT_STATE_KEY] = dict(live_state)
    account_meta = getattr(account, "position_meta", None)
    if isinstance(account_meta, dict):
        symbol_meta = account_meta.setdefault(symbol, {})
        changed = False

        def persisted_state_value(value):
            if not isinstance(value, dict):
                return value
            return {
                key: persisted_state_value(item)
                for key, item in value.items()
                if key != "quote_timestamp_ms"
            }

        if isinstance(symbol_meta, dict):
            for key, value in (
                (LOBSTER_EXIT_STATE_KEY, monitor_state),
                (LOBSTER_LIVE_EXIT_STATE_KEY, live_state),
            ):
                if isinstance(value, dict):
                    previous = symbol_meta.get(key)
                    if persisted_state_value(previous) != persisted_state_value(value):
                        changed = True
                    symbol_meta[key] = dict(value)
            if isinstance(live_state, dict):
                for key in ("highest_price", "lowest_price"):
                    value = live_state.get(key)
                    if value is not None and symbol_meta.get(key) != value:
                        symbol_meta[key] = value
                        changed = True
        account_position = getattr(account, "positions", {}).get(symbol)
        if isinstance(account_position, dict) and isinstance(live_state, dict):
            account_extra = account_position.get("extra")
            if not isinstance(account_extra, dict):
                account_extra = {}
                account_position["extra"] = account_extra
            account_extra[LOBSTER_LIVE_EXIT_STATE_KEY] = dict(live_state)
            if isinstance(monitor_state, dict):
                account_extra[LOBSTER_EXIT_STATE_KEY] = dict(monitor_state)
            for key in ("highest_price", "lowest_price"):
                if live_state.get(key) is not None:
                    account_position[key] = live_state[key]
        if changed:
            save_account = getattr(account, "save_state", None)
            if callable(save_account):
                save_account()
    if persist and state_machine is not None:
        state_machine.save()
    if exit_reason is not None:
        intent_type = IntentType.CLOSE_PARTIAL if close_ratio < 1.0 else IntentType.CLOSE_ALL
        if intent_type == IntentType.CLOSE_PARTIAL and isinstance(position.extra, dict):
            position.extra["partial_tp_done"] = True
            position.extra["partial_tp_reason"] = exit_reason
        return True, TradeIntent(
            intent_type, symbol=symbol, side=position.side,
            price=price, close_ratio=close_ratio, reason=exit_reason,
            indicators={"lobster_three_layer_exit": exit_details, "exit_reason": exit_reason},
        )
    return True, TradeIntent(
        IntentType.NONE, symbol=symbol,
        reason="LOBSTER_HOLD_THREE_LAYER_DEFENSE",
    )


def _order_result_requires_reconciliation(result: Any) -> bool:
    return str(getattr(result, "status", "") or "").upper() in {
        "UNKNOWN", "PARTIALLY_FILLED", "POSITION_REMAINS",
        "PENDING", "NEW", "OPEN",
    }


def _mark_execution_reconciliation_required(
    state_machine: Any, account: Any, symbol: str, result: Any,
    persist: bool,
) -> None:
    status = str(getattr(result, "status", "") or "UNKNOWN").upper()
    state_machine.manual_review = True
    state_machine.reconciliation_required = True
    position = getattr(state_machine, "current_position", None)
    if position is not None:
        position.status = PositionStatus.CLOSING
        if isinstance(getattr(position, "extra", None), dict):
            position.extra.update({
                "execution_reconciliation_required": True,
                "execution_order_id": str(getattr(result, "order_id", "") or ""),
                "execution_order_status": status,
            })
            if position.extra.get("htf_exit_state") == "EXIT_EXECUTING":
                position.extra["htf_exit_state"] = "RECONCILIATION_REQUIRED"
    if account is not None:
        account.manual_review = True
        account.reconciliation_required = True
        position_meta = getattr(account, "position_meta", None)
        if isinstance(position_meta, dict):
            position_meta.setdefault(symbol, {}).update({
                "manual_review": True,
                "reconciliation_required": True,
                "execution_order_id": str(getattr(result, "order_id", "") or ""),
                "execution_order_status": status,
            })
        if hasattr(account, "save_state"):
            account.save_state()
    if persist:
        state_machine.save()
    logger.critical(
        "STEP4_EXECUTION_RECONCILIATION_REQUIRED symbol=%s status=%s order_id=%s message=%s",
        symbol, status, getattr(result, "order_id", ""), getattr(result, "message", ""),
    )


def _kc2bar_candidates(frame, symbol, quote):
    from core.services.entry_contract import evaluate_entry_contract
    from core.services.wait_entry_authority import WaitEntryAuthority

    if (
        frame is None
        or frame.empty
        or not frame.attrs.get("entry_finality_verified")
        or frame.attrs.get("timeframe_ms") != 60_000
    ):
        return []
    candidates = []
    for side in ("LONG", "SHORT"):
        code = f"KC_2BAR_CONFIRM_{side}"
        decision = evaluate_entry_contract(
            frame,
            price=quote,
            code=code,
            symbol=symbol,
        )
        if (
            not isinstance(decision, dict)
            or decision.get("action") != "ENTER"
            or decision.get("side") != side
            or decision.get("entry_phase") != "KC_2BAR_CLOSED_CONFIRM"
        ):
            continue
        breakout_bar_id = decision.get("breakout_bar_id")
        confirmation_bar_id = decision.get("pair_confirmation_bar_id")
        live_bar_id = decision.get("confirmation_bar_id")
        try:
            breakout_bar_id = int(float(breakout_bar_id))
            confirmation_bar_id = int(float(confirmation_bar_id))
            live_bar_id = int(float(live_bar_id))
        except (TypeError, ValueError, OverflowError):
            continue
        if (
            breakout_bar_id <= 0
            or confirmation_bar_id != breakout_bar_id + 60_000
            or live_bar_id != confirmation_bar_id + 60_000
        ):
            continue
        # Claims hash canonical integer candle IDs. Normalize the signal copy
        # too, otherwise an equivalent float ID (``123.0``) hashes differently
        # at the engine's final authorization check (``123``).
        decision = dict(decision)
        decision["breakout_bar_id"] = breakout_bar_id
        decision["pair_confirmation_bar_id"] = confirmation_bar_id
        decision["confirmation_bar_id"] = live_bar_id
        signal_id = str(decision.get("pending_signal_id") or "")
        if signal_id != f"{side}:{breakout_bar_id}:{confirmation_bar_id}":
            continue
        trigger_id = hashlib.sha256(
            (
                f"KC2BAR|{WaitEntryAuthority.canonical_symbol(symbol)}|{side}|{breakout_bar_id}|"
                f"{confirmation_bar_id}|{live_bar_id}"
            ).encode("utf-8"),
        ).hexdigest()
        candidates.append({
            "status": "TRIGGER_AVAILABLE",
            "authority": "KC2BAR",
            "trigger_id": trigger_id,
            "symbol": symbol,
            "side": side,
            "live_bar_id": live_bar_id,
            "setup_bar_id": breakout_bar_id,
            "signal": decision,
            "quote": float(quote),
            "atr": float(decision.get("entry_atr") or 0.0),
        })
    return candidates


def _filter_authorities_by_kc_direction(authorities, _frame):
    """Keep candidates intact; opposite authorities require explicit arbitration."""
    return authorities, None


def _dispatch_wait_outbox(authority, symbol):
    events = authority.pending_events(symbol)
    if not events:
        return
    for event in events:
        logger.info(
            "WAIT_OUTBOX_EVENT %s",
            json.dumps(event, sort_keys=True, separators=(",", ":")),
        )
    authority.acknowledge_events([event["event_id"] for event in events])


def _fresh_wait_quote(engine, symbol):
    from core.config import WATCHDOG_MAX_TIMEOUT_SECONDS

    quote_provider = getattr(engine, "_wait_quote_snapshot", None)
    if not callable(quote_provider):
        return None
    snapshot = quote_provider(symbol)
    try:
        price = float(snapshot["price"])
        observed_at = float(snapshot["observed_at"])
        age = time.monotonic() - observed_at
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (
        not math.isfinite(price)
        or price <= 0
        or not math.isfinite(observed_at)
        or age < 0
        or age > WATCHDOG_MAX_TIMEOUT_SECONDS
    ):
        return None
    return price


def _observe_wait_entry(
    engine, symbol, frame, quote, position_open,
):
    from core.config import PAPER_TRADING
    from core.services.candle_data import closed_entry_candles

    authority = getattr(engine, "wait_entry_authority", None)
    if authority is None or frame is None or frame.empty:
        return None
    if (
        not frame.attrs.get("entry_finality_verified")
        or frame.attrs.get("timeframe_ms") != 60_000
    ):
        return None
    closed = closed_entry_candles(frame)
    fresh_quote = _fresh_wait_quote(engine, symbol)
    quote_fresh = fresh_quote is not None
    if fresh_quote is not None:
        quote = fresh_quote
    live_row = frame.iloc[-1].to_dict()
    if quote_fresh and not bool(live_row.get("is_closed", False)):
        live_row["close"] = quote
        live_row["high"] = max(float(live_row["high"]), quote)
        live_row["low"] = min(float(live_row["low"]), quote)
    latest_closed_atr = (
        float(closed.iloc[-1]["atr"])
        if not closed.empty and "atr" in closed
        else 0.0
    )
    live_row["atr"] = latest_closed_atr
    live_row["is_closed"] = bool(live_row.get("is_closed", False))
    closed_rows = closed.tail(2).to_dict("records")
    for row in closed_rows:
        row["is_closed"] = True
    account = engine.account
    position_state_verified = isinstance(getattr(account, "positions", None), dict)
    if not PAPER_TRADING:
        position_state_verified = (
            position_state_verified
            and time.time() - float(getattr(account, "last_sync_at", 0.0)) <= 5.0
        )
    result = authority.observe(
        symbol,
        closed_rows,
        live_row,
        quote,
        quote_fresh=quote_fresh,
        position_open=position_open,
        authoritative_position_state=position_state_verified,
        position_flat_timestamp_ms=(
            getattr(account, "last_closed_at", {}).get(symbol)
            if isinstance(getattr(account, "last_closed_at", None), dict)
            else None
        ),
    )
    signal_bar = (
        closed.iloc[-1].get("timestamp")
        if not closed.empty and "timestamp" in closed
        else live_row.get("timestamp")
    )
    if result.get("status") in ("TRIGGER_AVAILABLE", "TRIGGER_CLAIMED"):
        trigger_id = str(result.get("trigger_id") or "")
        audited = getattr(engine, "_wait_audited_trigger_ids", None)
        if not isinstance(audited, dict):
            audited = engine._wait_audited_trigger_ids = {}
        if trigger_id and audited.get(symbol) != trigger_id:
            from core.services.order_audit_trail import OrderAuditTrail

            signal_id = OrderAuditTrail.signal_id(
                symbol, str(result.get("side") or "NONE"), signal_bar,
            )
            OrderAuditTrail.record_signal_generated(
                symbol=symbol,
                side=str(result.get("side") or "NONE"),
                price=float(quote),
                source="WAIT_LIVE_BIG_TRIGGER",
                bar_timestamp=float(signal_bar or 0.0),
                signal_id=signal_id,
            )
            audited[symbol] = trigger_id
        logger.info(
            "WAIT_ENTRY_CANDIDATE symbol=%s side=%s trigger=%s status=%s",
            symbol, result.get("side"), result.get("trigger_id"),
            result.get("status"),
        )
        return result
    log_entry_gate(
        engine,
        symbol,
        str(result.get("side") or "NONE"),
        "WAIT_ENTRY",
        str(result.get("status") or "WAIT_ENTRY_NO_RESULT"),
        signal_bar,
    )
    return None


async def _run_wait_authorities(
    engine, symbol, frame, quote, daily_halt, exit_only, position_was_open,
    *, include_kc2bar=True,
):
    authority = getattr(engine, "wait_entry_authority", None)
    if authority is None:
        return False
    account = engine.account
    await _reconcile_wait_claims(engine, symbol)
    if symbol in getattr(account, "positions", {}):
        log_entry_gate(
            engine, symbol, "NONE", "WAIT_ENTRY", "WAIT_POSITION_OPEN",
            frame.iloc[-1].get("timestamp") if frame is not None and not frame.empty else None,
        )
        authority.suspend_for_position(symbol)
        _dispatch_wait_outbox(authority, symbol)
        return False

    boundary_provider = getattr(engine, "_entry_boundary_frame", None)
    if not callable(boundary_provider):
        logger.warning(
            "WAIT_ENTRY_BLOCK symbol=%s reason=FINALITY_PROVIDER_MISSING",
            symbol,
        )
        log_entry_gate(
            engine, symbol, "NONE", "WAIT_ENTRY", "FINALITY_PROVIDER_MISSING",
            frame.iloc[-1].get("timestamp") if frame is not None and not frame.empty else None,
        )
        return False
    try:
        entry_frame = await boundary_provider(symbol, timeframe_ms=60_000)
    except Exception:
        logger.exception(
            "WAIT_ENTRY_BLOCK symbol=%s reason=FINALITY_REFRESH_FAILED",
            symbol,
        )
        log_entry_gate(
            engine, symbol, "NONE", "WAIT_ENTRY", "FINALITY_REFRESH_FAILED",
            frame.iloc[-1].get("timestamp") if frame is not None and not frame.empty else None,
        )
        return False
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled

    if (
        entry_frame is None
        or entry_frame.empty
        or (
            not lobster_5m_policy_enabled(symbol)
            and (
                not entry_frame.attrs.get("entry_finality_verified")
                or entry_frame.attrs.get("timeframe_ms") != 60_000
            )
        )
    ):
        logger.warning(
            "WAIT_ENTRY_BLOCK symbol=%s reason=UNVERIFIED_FINALITY_FRAME",
            symbol,
        )
        log_entry_gate(
            engine, symbol, "NONE", "WAIT_ENTRY", "UNVERIFIED_FINALITY_FRAME",
            frame.iloc[-1].get("timestamp") if frame is not None and not frame.empty else None,
        )
        return False

    wait_candidate = _observe_wait_entry(
        engine, symbol, entry_frame, quote, position_open=False,
    )
    _dispatch_wait_outbox(authority, symbol)

    current_quote = _fresh_wait_quote(engine, symbol)
    if current_quote is None:
        return False
    candidates = []
    if wait_candidate is not None:
        candidates.append({**wait_candidate, "authority": "WAIT"})
    if include_kc2bar:
        candidates.extend(_kc2bar_candidates(entry_frame, symbol, current_quote))
    candidates = [
        item for item in candidates
        if not authority.is_arbitration_blocked(str(item.get("trigger_id") or ""))
    ]
    arbitration = authority.arbitrate(candidates)
    if arbitration["status"] == "BLOCKED_OPPOSITE_AUTHORITIES":
        authority.block_conflicting_authorities(candidates)
        logger.warning(
            "ENTRY_AUTHORITY_ARBITRATION_BLOCK symbol=%s sides=%s",
            symbol, sorted({item["side"] for item in candidates}),
        )
        log_entry_gate(
            engine, symbol, "NONE", "WAIT_ENTRY", "BLOCKED_OPPOSITE_AUTHORITIES",
            entry_frame.iloc[-1].get("timestamp"),
        )
        return False
    if arbitration["status"] == "NO_AUTHORITY":
        return False
    if (
        daily_halt
        or exit_only
        or symbol in getattr(account, "closing_lock", set())
        or symbol in getattr(account, "pending_limit_orders", {})
        or authority.has_unknown_claims()
    ):
        reason = (
            "DAILY_HALT" if daily_halt else
            "EXIT_ONLY" if exit_only else
            "CLOSING_LOCK" if symbol in getattr(account, "closing_lock", set()) else
            "PENDING_ORDER" if symbol in getattr(account, "pending_limit_orders", {}) else
            "UNKNOWN_ORDER_CLAIM"
        )
        log_entry_gate(
            engine, symbol, str(arbitration["winner"].get("side") or "NONE"),
            "WAIT_ORDER_SAFETY", reason,
            entry_frame.iloc[-1].get("timestamp"),
        )
        return False

    winner = arbitration["winner"]
    if winner["authority"] == "WAIT":
        # 最高防火牆否決權（規則 1）：所有從 WAIT_ENTRY 轉為 龙虾/USDT 開多 SIGNAL 的請求，
        # 必須先經過 entry_firewall.py 統一防火牆檢查，嚴禁任何舊權限繞過！
        if lobster_5m_policy_enabled(symbol) and str(winner.get("side") or "").upper() == "LONG":
            from core.services.entry_firewall import evaluate_lobster_long_entry_firewall
            wait_frame_3m = (
                (getattr(entry_frame, "attrs", {}) or {}).get("df_3m")
                if isinstance(getattr(entry_frame, "attrs", None), dict)
                else None
            )
            if wait_frame_3m is None:
                for owner in (account, engine):
                    cached_3m = getattr(owner, "_macro_trend_frame_3m", None)
                    if isinstance(cached_3m, dict) and cached_3m.get(symbol) is not None:
                        wait_frame_3m = cached_3m[symbol]
                        break
            sm_map = getattr(engine, "_step4_state_machines", None)
            wait_sm = sm_map.get(symbol) if isinstance(sm_map, dict) else None
            fw_ok, fw_reason, fw_details = evaluate_lobster_long_entry_firewall(
                account,
                symbol,
                entry_frame,
                current_quote,
                frame_3m=wait_frame_3m,
                state_machine=wait_sm,
                wait_authority=authority,
                except_trigger_id=winner.get("trigger_id"),
                current_bar_open_ms=winner.get("live_bar_id"),
            )
            if not fw_ok:
                log_entry_gate(
                    engine, symbol, "LONG", "SIGNAL", str(fw_reason),
                    winner.get("live_bar_id") or entry_frame.iloc[-1].get("timestamp"),
                    gate="LOBSTER_LONG_FIREWALL",
                    reason_code=str(fw_reason),
                    entry_details=fw_details,
                )
                logger.warning(
                    "WAIT_ENTRY_LOBSTER_LONG_FIREWALL_BLOCK symbol=%s trigger=%s reason=%s",
                    symbol, winner.get("trigger_id"), fw_reason,
                )
                return False
        submitted = await _submit_wait_entry(
            engine, symbol, entry_frame, winner,
        )
    else:
        submitted = await _submit_kc2bar_entry(
            engine, symbol, entry_frame, winner,
        )
    if symbol in getattr(account, "positions", {}):
        authority.suspend_for_position(symbol)
    _dispatch_wait_outbox(authority, symbol)
    return bool(submitted)


async def _reconcile_wait_claims(engine, symbol):
    authority = getattr(engine, "wait_entry_authority", None)
    if authority is None:
        return
    claims = authority.unknown_claims(symbol)
    if not claims:
        return
    account = engine.account
    reconciler = getattr(account, "reconcile_wait_entry_claims", None)
    if callable(reconciler):
        await reconciler(authority, symbol)
        return
    from core.symbol_aliases import to_canonical_display_symbol

    canonical = to_canonical_display_symbol(symbol)
    for attribute in ("_paper_entry_in_progress", "_step4_entry_in_progress",
                      "pending_limit_orders"):
        entries = getattr(account, attribute, ())
        if any(to_canonical_display_symbol(str(key)) == canonical for key in entries):
            return
    for claim in claims:
        position = account.positions.get(symbol)
        if position is None:
            # Absence from the account alone does not prove a submitted order failed.
            continue
        position_claim_id = (
            position.get("entry_authority_claim_id")
            or position.get("wait_trigger_id")
            if position
            else None
        )
        position_identity_matches = bool(
            position
            and position_claim_id == claim["trigger_id"]
            and position.get("position_uuid") == claim.get("position_uuid")
        )
        if position is not None and not position_identity_matches:
            continue
        quantity = float(position.get("qty") or 0.0) if position else 0.0
        authority.reconcile(
            claim["trigger_id"],
            filled_qty=quantity,
            position_present=position_identity_matches,
            order_reconciled=True,
        )


async def _submit_wait_entry(engine, symbol, frame, candidate):
    authority = engine.wait_entry_authority
    if candidate.get("status") != "TRIGGER_AVAILABLE":
        return False
    trigger_id = str(candidate.get("trigger_id") or "")
    if not trigger_id or not authority.claim(trigger_id):
        return False
    client_order_id = "WAIT" + trigger_id[:32]
    if not authority.bind_order_identity(trigger_id, client_order_id):
        authority.resolve(
            trigger_id,
            filled_qty=0.0,
            position_present=False,
            outcome="FAILED",
        )
        return False
    return await _submit_claimed_authority(
        engine,
        symbol,
        frame,
        candidate,
        authority_kind="WAIT",
        client_order_id=client_order_id,
        metadata={
            "wait_trigger": dict(candidate),
            "wait_trigger_id": trigger_id,
            "wait_client_order_id": client_order_id,
        },
    )


async def _submit_kc2bar_entry(engine, symbol, frame, candidate):
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol):
        logger.warning(
            "KC2BAR_ENTRY_SUBMISSION_BLOCKED symbol=%s reason=LOBSTER_5M_STATE_MACHINE_ONLY",
            symbol,
        )
        return False
    authority = engine.wait_entry_authority
    trigger_id = str(candidate.get("trigger_id") or "")
    client_order_id = "KC2BAR" + trigger_id[:30]
    if not trigger_id or not authority.claim_external(
        trigger_id,
        symbol=symbol,
        side=str(candidate["side"]),
        authority="KC2BAR",
        live_bar_id=int(candidate["live_bar_id"]),
        setup_bar_id=int(candidate["setup_bar_id"]),
        client_order_id=client_order_id,
    ):
        return False
    return await _submit_claimed_authority(
        engine,
        symbol,
        frame,
        candidate,
        authority_kind="KC2BAR",
        client_order_id=client_order_id,
        metadata={
            "kc2bar_signal": dict(candidate["signal"]),
            "kc2bar_signal_id": trigger_id,
        },
    )


async def _submit_claimed_authority(
    engine,
    symbol,
    frame,
    candidate,
    *,
    authority_kind,
    client_order_id,
    metadata,
):
    authority = engine.wait_entry_authority
    trigger_id = str(candidate["trigger_id"])
    entry_metadata = {
        **metadata,
        "entry_authority": authority_kind,
        "entry_authority_claim_id": trigger_id,
        "entry_client_order_id": client_order_id,
        "position_uuid": authority.position_uuid_for_trigger(trigger_id),
    }

    def mark_unknown():
        position = engine.account.positions.get(symbol)
        matches_claim = bool(
            position
            and position.get("entry_authority_claim_id") == trigger_id
            and position.get("position_uuid") == authority.position_uuid_for_trigger(trigger_id)
        )
        authority.resolve(
            trigger_id,
            filled_qty=float(position.get("qty") or 0.0) if matches_claim else 0.0,
            position_present=matches_claim,
            outcome="UNKNOWN",
        )

    try:
        opened = await engine.execute_dual_tf_entry(
            symbol=symbol,
            frame=frame,
            price=float(candidate["quote"]),
            side=str(candidate["side"]),
            mode_name=(
                "WAIT_LIVE_BIG_TRIGGER"
                if authority_kind == "WAIT"
                else str(candidate["signal"]["type"])
            ),
            meta_dict=entry_metadata,
            entry_mode="CHANNEL_SWING",
        )
    except asyncio.CancelledError:
        mark_unknown()
        logger.warning(
            "%s_ENTRY_SUBMISSION_CANCELLED_UNKNOWN symbol=%s side=%s trigger=%s",
            authority_kind, symbol, candidate.get("side"), trigger_id,
        )
        raise
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc).startswith(
            "[FORBIDDEN_ENTRY]",
        ):
            failure_reason = str(exc)[:500]
            authority.resolve(
                trigger_id,
                filled_qty=0.0,
                position_present=False,
                outcome="FAILED",
                failure_reason=failure_reason,
            )
            from core.services.candle_data import log_entry_gate
            log_entry_gate(
                engine,
                symbol,
                str(candidate.get("side") or "NONE"),
                "EXECUTION",
                failure_reason,
                candidate.get("live_bar_id"),
                quote=candidate.get("quote"),
                trigger_id=trigger_id,
            )
            logger.warning(
                "%s_ENTRY_REJECTED_BEFORE_SUBMIT symbol=%s side=%s trigger=%s reason=%s",
                authority_kind,
                symbol,
                candidate.get("side"),
                trigger_id,
                exc,
            )
            return False
        mark_unknown()
        logger.exception(
            "%s_ENTRY_SUBMISSION_UNKNOWN symbol=%s side=%s trigger=%s",
            authority_kind, symbol, candidate.get("side"), trigger_id,
        )
        raise

    position = engine.account.positions.get(symbol)
    quantity = float(position.get("qty") or 0.0) if position else 0.0
    execution = getattr(engine.account, "wait_entry_execution", {}).get(symbol)
    terminal = isinstance(execution, dict) and execution.get("status") in {
        "closed", "canceled", "expired", "rejected",
    }
    remaining_reconciled = not hasattr(engine.account, "last_sync_at")
    execution_reconciled = remaining_reconciled or terminal
    filled_quantity = quantity
    if hasattr(engine.account, "last_sync_at"):
        if isinstance(execution, dict):
            filled_quantity = float(execution.get("filled_qty") or 0.0)
            remaining_reconciled = bool(
                terminal
                and execution.get("requested_qty") is not None
                and filled_quantity > 0
                and position is not None
                and position.get("entry_authority_claim_id") == trigger_id
                and position.get("position_uuid")
                == authority.position_uuid_for_trigger(trigger_id)
                and math.isclose(
                    quantity, filled_quantity, rel_tol=1e-8, abs_tol=1e-12,
                )
            )
    if opened and position and quantity > 0:
        outcome = authority.resolve(
            trigger_id,
            filled_qty=filled_quantity,
            position_present=True,
            outcome="FILLED",
            remaining_reconciled=remaining_reconciled,
        )
        if not remaining_reconciled or outcome != "CONSUMED":
            return False

        from core.models.paper_account_tracker import PaperAccountTracker
        from core.models.trading_types import PositionStateMachine

        state_machines = getattr(engine, "_step4_state_machines", None)
        if not isinstance(state_machines, dict):
            state_machines = engine._step4_state_machines = {}
        state_machine = state_machines.get(symbol)
        if state_machine is None:
            safe_symbol = symbol.replace("/", "_").replace(":", "_")
            state_path = os.path.join("data", f"state_machine_{safe_symbol}.json")
            state_machine = PositionStateMachine.load_from_file(state_path, symbol=symbol)
            if state_machine is None:
                state_machine = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
            else:
                state_machine.cooldown_bars_config = 0
            state_machines[symbol] = state_machine

        tracker = getattr(engine, "_paper_tracker", None)
        if tracker is None:
            tracker = engine._paper_tracker = PaperAccountTracker(auto_resume=True)
        engine.account._paper_tracker = tracker
        synced = _sync_confirmed_wait_position(
            state_machine,
            tracker,
            engine,
            symbol,
            trigger_id=trigger_id,
            persist=bool(getattr(engine, "persist_state", True)),
        )
        if not synced:
            logger.critical(
                "WAIT_ENTRY_STEP4_SYNC_REQUIRED symbol=%s trigger=%s qty=%.12g",
                symbol,
                trigger_id,
                filled_quantity,
            )
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            from core.services.post_exit_reentry_guard import record_lobster_entry_1m_bar
            record_lobster_entry_1m_bar(
                engine.account,
                symbol,
                str(candidate.get("side") or ""),
                candidate.get("live_bar_id"),
                state_machine=state_machine,
            )
        return synced
    failure_reason = (
        str(execution.get("reason") or execution.get("status") or "")
        if isinstance(execution, dict)
        else ("ENTRY_RETURNED_FALSE" if not opened else "POSITION_NOT_CONFIRMED")
    )
    authority.resolve(
        trigger_id,
        filled_qty=filled_quantity,
        position_present=bool(position),
        outcome=(
            "FAILED"
            if (
                not opened
                and not position
                and execution_reconciled
            )
            else "UNKNOWN"
        ),
        failure_reason=failure_reason,
    )
    if failure_reason:
        from core.services.candle_data import log_entry_gate
        log_entry_gate(
            engine,
            symbol,
            str(candidate.get("side") or "NONE"),
            "EXECUTION",
            failure_reason[:500],
            candidate.get("live_bar_id"),
            quote=candidate.get("quote"),
            trigger_id=trigger_id,
        )
    return False


async def _run_step4_dry_run_pipeline(
    engine, symbol: str, frame: Any, quote: float,
    *, _allow_lobster_immediate_flip: bool = True,
) -> None:
    """Step 4 Dry-Run: Feed real-time data to KCMaOiMemeStrategy and update PositionStateMachine."""
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    lobster_policy_active = lobster_5m_policy_enabled(symbol)
    if frame is None or getattr(frame, "empty", True) or len(frame) < (1 if lobster_policy_active else 20):
        return

    from core.services.candle_data import closed_entry_candles
    if lobster_policy_active:
        attrs = getattr(frame, "attrs", {}) or {}
        frame_3m = attrs.get("df_3m") if isinstance(attrs, dict) else None
        if frame_3m is None:
            fetch_klines = getattr(engine, "fetch_klines", None)
            if callable(fetch_klines):
                try:
                    fetched_3m = await fetch_klines(
                        symbol, timeframe="3m", limit=100, keep_live=True,
                    )
                    if fetched_3m is not None and not fetched_3m.empty:
                        frame_3m = engine.strategy.compute_indicators(fetched_3m.copy())
                except Exception as exc:
                    logger.warning(
                        "LOBSTER_3M_KLINE_FETCH_FAILED symbol=%s error=%s",
                        symbol, f"{type(exc).__name__}: {exc}",
                    )
        if frame_3m is not None and not getattr(frame_3m, "empty", True):
            frame.attrs["df_3m"] = frame_3m
            engine_frames = getattr(engine, "_macro_trend_frame_3m", None)
            if not isinstance(engine_frames, dict):
                engine_frames = engine._macro_trend_frame_3m = {}
            engine_frames[symbol] = frame_3m.copy()
            account = getattr(engine, "account", None)
            if account is not None:
                account_frames = getattr(account, "_macro_trend_frame_3m", None)
                if not isinstance(account_frames, dict):
                    account_frames = account._macro_trend_frame_3m = {}
                account_frames[symbol] = frame_3m.copy()

    decision_frame = closed_entry_candles(frame)
    if decision_frame.empty or (
        not lobster_policy_active and len(decision_frame) < 20
    ):
        return

    from core.models.trading_types import (
        PositionStateMachine, PositionStatus, Side, IntentType, TradeIntent,
    )
    from core.gateway.order_gateway import OrderGateway
    from core.strategies.kc_ma_oi_meme_strategy import KCMaOiMemeStrategy, StrategyInput

    # 1. 取得或初始化該幣種專屬的狀態機與網關實例 (避免跨幣種污染，支援重啟持久化)
    persist_enabled = getattr(engine, "persist_state", True)
    state_machines = getattr(engine, "_step4_state_machines", None)
    if state_machines is None:
        state_machines = engine._step4_state_machines = {}
    if symbol not in state_machines:
        safe_sym = symbol.replace("/", "_").replace(":", "_")
        state_file = os.path.join("data", f"state_machine_{safe_sym}.json")
        loaded_sm = PositionStateMachine.load_from_file(state_file, symbol=symbol) if persist_enabled else None
        if loaded_sm is not None:
            loaded_sm.cooldown_bars_config = 0
            if loaded_sm.status == PositionStatus.OPEN and (
                loaded_sm.current_position is None or float(getattr(loaded_sm.current_position, "qty", 0.0) or 0.0) <= 0
            ):
                logger.warning("🧹 [STEP4_STATE_HEAL] %s 偵測到 0 顆數無效持倉，自動重置為 NONE", symbol)
                loaded_sm.status = PositionStatus.NONE
                loaded_sm.current_position = None
                if persist_enabled:
                    loaded_sm.save()
            state_machines[symbol] = loaded_sm
            logger.info("🔄 [STEP4_STATE_RESTORED] symbol=%s status=%s pos=%s", symbol, loaded_sm.status.value, loaded_sm.current_position is not None)
        else:
            # 2026-11-22 最新授權：常規平倉冷卻期 = 0 根，WS spike 熔斷由 CIRCUIT_BREAKER 管
            state_machines[symbol] = PositionStateMachine(symbol=symbol, cooldown_bars_config=0)
    sm = state_machines[symbol]

    from core.paper_account import PaperAccount
    is_paper_account = isinstance(getattr(engine, "account", None), PaperAccount)
    if isinstance(getattr(engine, "account", None), PaperAccount):
        engine.account._step4_state_machines = state_machines
        cross_locks = getattr(engine.account, "_paper_cross_entry_locks", None)
        if not isinstance(cross_locks, dict):
            cross_locks = engine.account._paper_cross_entry_locks = {}
        engine._paper_cross_entry_locks = cross_locks
        # Serialize both Step4 and legacy paper entries on the same symbol key.
        engine._step4_entry_locks = cross_locks
        if not isinstance(getattr(engine, "_step4_entry_in_progress", None), set):
            engine._step4_entry_in_progress = set()
        if not isinstance(getattr(engine, "_step4_close_in_progress", None), set):
            engine._step4_close_in_progress = set()
        engine.account._step4_entry_in_progress = engine._step4_entry_in_progress
        engine.account._step4_close_in_progress = engine._step4_close_in_progress

    gateway = getattr(engine, "_step4_order_gateway", None)
    if gateway is None:
        exchange_inst = getattr(engine, "execution_exchange", None) or getattr(engine, "exchange", None)
        gateway = engine._step4_order_gateway = OrderGateway(exchange=exchange_inst)

    strategy = getattr(engine, "_step4_kc_strategy", None)
    if strategy is None:
        strategy = engine._step4_kc_strategy = KCMaOiMemeStrategy()

    paper_tracker = getattr(engine, "_paper_tracker", None)
    if paper_tracker is None:
        from core.models.paper_account_tracker import PaperAccountTracker
        paper_tracker = engine._paper_tracker = PaperAccountTracker(auto_resume=True)
    if getattr(engine, "account", None) is not None:
        engine.account._paper_tracker = paper_tracker

    from core.services.unified_execution_saga import (
        SQLiteExecutionStore,
        reconcile_three_way_startup,
    )
    exec_store = getattr(engine, "_sqlite_exec_store", None)
    if exec_store is None and persist_enabled:
        exec_store = engine._sqlite_exec_store = SQLiteExecutionStore()

    if is_paper_account:
        _restore_step4_position_from_matching_ledgers(
            sm, paper_tracker, engine, symbol, persist_enabled,
        )
        _sync_confirmed_wait_position(
            sm,
            paper_tracker,
            engine,
            symbol,
            persist=persist_enabled,
        )
        _repair_step4_account_open_timestamp(
            sm, engine.account, symbol, persist_enabled,
        )
        # 2026-11-29 修正：對帳前先自我修復殘留 SM 持倉。SM 仍持有持倉但
        # 帳戶與帳務皆無持倉時，對帳會永遠 halt 於 THREE_WAY_PRESENCE_MISMATCH，
        # 先修復再讓 pipeline 繼續。
        if _heal_stale_step4_position(sm, paper_tracker, engine, symbol, persist_enabled):
            return
        if _heal_stale_step4_account_position(sm, paper_tracker, engine, symbol, persist_enabled):
            return
    if is_paper_account:
        # 2026-11-29 修正：先執行三方對帳再判定 halt。
        # 舊版先看旗標就 return，對帳永遠不會跑 ➔ 殘留旗標自我延續、永久死鎖。
        # 現行語義：對帳是單一事實來源；三方一致時對帳會自動清除殘留旗標（self-heal），
        # 只有存在真正的硬性不一致（unresolved saga / presence mismatch / stuck CLOSING 等）才 halt。
        rec_report = None
        if persist_enabled or exec_store is not None:
            rec_report = reconcile_three_way_startup(
                symbol,
                getattr(engine, "account", None),
                sm,
                paper_tracker,
                store=exec_store,
                persist=persist_enabled,
            )
            if not rec_report.reconciled:
                logger.critical(
                    "🛑 [STEP4_STARTUP_RECONCILE_HALT] symbol=%s reasons=%s",
                    symbol, rec_report.reasons,
                )
                return
        # 非持久化路徑（persist 關閉且無 exec_store）：對帳不會被執行，
        # 保留舊的旗標 halt 作為唯一防線，避免未對帳狀態下盲目放行。
        if (
            rec_report is None
            and (
                getattr(engine.account, "manual_review", False)
                or getattr(engine.account, "reconciliation_required", False)
                or getattr(sm, "manual_review", False)
                or getattr(sm, "reconciliation_required", False)
            )
        ):
            logger.critical(
                "🛑 [STEP4_MANUAL_REVIEW_HALT] symbol=%s 處於 MANUAL_REVIEW / RECONCILIATION_REQUIRED 狀態（非持久化路徑），禁止自動交易",
                symbol,
            )
            return

    if is_paper_account:
        _ensure_step4_position_identity(sm, paper_tracker, symbol, persist_enabled)
    if is_paper_account and _reconcile_step4_ledger_state(
        sm, paper_tracker, symbol, persist_enabled,
    ):
        return

    from core.services.paper_dual_trend_policy import (
        current_1m_candle_open_time_ms,
        is_entry_candle_locked,
        update_wave_direction,
    )
    now_ms = int(time.time() * 1000)
    current_bar_open_ms = current_1m_candle_open_time_ms(frame, now_ms)

    from core.services.trade_execution_guard import get_symbol_exec_guard
    exec_guard = get_symbol_exec_guard(engine, symbol)
    if sm.current_position is not None and exec_guard.last_open_ts <= 0:
        pos_open_ms = float(getattr(sm.current_position, "open_timestamp_ms", 0) or 0)
        if pos_open_ms > 0:
            exec_guard.record_open(pos_open_ms / 1000.0)
    if sm.last_closed_side is not None and sm.last_closed_timestamp_ms > 0 and exec_guard.last_close_ts <= 0:
        exec_guard.record_close(sm.last_closed_side.value, sm.last_closed_timestamp_ms / 1000.0)

    # Wave counts follow a completed higher-timeframe direction, not noisy 1m turns.
    from core.gates.htf_trend_lock import htf_direction
    htf_dir = htf_direction(frame)
    wave_direction = htf_dir
    curr_macro_trend = (
        wave_direction if wave_direction in ("UPTREND", "DOWNTREND")
        else getattr(sm, "wave_trend_direction", None)
    )
    wave_direction_changed = update_wave_direction(sm, wave_direction)
    if wave_direction_changed:
        sm.cooldown_remaining_bars = 0
        sm.last_exit_reason = ""
        sm.last_close_ts = 0.0
        if not is_paper_account:
            exec_guard.last_close_ts = 0.0
        logger.info(
            "🌊 [WAVE_RESET] %s %s 方向變更為 %s，波段計數歸零重置",
            symbol,
            "大週期",
            wave_direction,
        )

    # 1b. 狀態對帳 (Reconciliation): 同步外部平倉或交易所 STOP_MARKET 觸發
    try:
        rec_res = await gateway.reconcile_position(
            symbol=symbol,
            state_machine=sm,
            current_quote=quote,
            current_candle_open_time_ms=current_bar_open_ms,
        )
        if rec_res and rec_res.get("reconciled"):
            exec_guard.record_close(rec_res.get("side", ""))
            open_ms = rec_res.get("open_timestamp_ms") or (sm.current_position.open_timestamp_ms if sm.current_position else 0.0)
            entry_r = rec_res.get("entry_reason") or ((sm.current_position.extra or {}).get("entry_reason") if sm.current_position else "")
            paper_tracker.on_realized_pnl(
                symbol=symbol,
                side=rec_res.get("side", ""),
                entry_price=rec_res.get("entry_price", 0.0),
                exit_price=rec_res.get("exit_price", 0.0),
                qty=rec_res.get("qty", 0.0),
                realized_pnl=rec_res.get("realized_pnl", 0.0),
                reason=rec_res.get("reason") or rec_res.get("event", "RECONCILED"),
                extra={
                    "source": "RECONCILIATION",
                    "action": "CLOSE_ALL",
                    "open_timestamp_ms": open_ms,
                    "entry_reason": entry_r,
                },
                close_fee=(
                    float(rec_res.get("qty", 0.0) or 0.0)
                    * float(rec_res.get("exit_price", 0.0) or 0.0)
                    * TAKER_FEE_RATE
                ),
                position_id=rec_res.get("position_id"),
                trade_uid=(
                    f"{rec_res['position_id']}:CLOSE"
                    if rec_res.get("position_id") else None
                ),
            )
            if persist_enabled:
                sm.save()
            # A stop fill is terminal for this runner pass; never evaluate a fresh
            # entry against the same quote/bar that just closed the position.
            return
    except Exception as rec_err:
        logger.error(f"[STEP4_RECONCILIATION_ERROR] {symbol} error={rec_err}", exc_info=True)

    # 2. 收線推進冷卻計時器
    if hasattr(frame, "iloc") and len(frame) > 0 and "timestamp" in frame.columns:
        last_closed_row = frame.iloc[-2] if not bool(frame.iloc[-1].get("is_closed", False)) else frame.iloc[-1]
        last_closed_bar_id = float(last_closed_row["timestamp"])
        last_seen = getattr(sm, "_last_seen_bar_id", 0.0)
        if last_closed_bar_id > last_seen:
            sm.on_bar_closed()
            sm._last_seen_bar_id = last_closed_bar_id
            if persist_enabled:
                sm.save()
            logger.debug(
                "⏱️ [STEP4_DRY_RUN] %s bar_advanced id=%s cooldown_left=%d status=%s",
                symbol, last_closed_bar_id, sm.cooldown_remaining_bars, sm.status.value,
            )

    # 3. 提取 OI 變化率與資金費率 (優先透過 MarketDerivativeService 串接真實即時數據)
    oi_chg = 0.0
    fr = 0.0
    exchange_for_data = getattr(engine, "exchange", None) or getattr(engine, "execution_exchange", None)
    if exchange_for_data:
        from core.services.market_derivative_service import derivative_service
        fr, oi_chg, curr_oi = await derivative_service.get_metrics(exchange=exchange_for_data, symbol=symbol)
        if not hasattr(engine, "funding_rates") or not isinstance(engine.funding_rates, dict):
            engine.funding_rates = {}
        engine.funding_rates[symbol] = {"fundingRate": fr, "timestamp": int(time.time() * 1000)}
        if not hasattr(engine, "open_interest_changes") or not isinstance(engine.open_interest_changes, dict):
            engine.open_interest_changes = {}
        engine.open_interest_changes[symbol] = oi_chg
    else:
        if hasattr(frame, "attrs"):
            oi_chg = float(frame.attrs.get("oi_change_pct") or frame.attrs.get("oi_change_rate") or 0.0)
            fr = float(frame.attrs.get("funding_rate") or 0.0)
        if oi_chg == 0.0 and hasattr(engine, "open_interest_changes"):
            oi_dict = getattr(engine, "open_interest_changes", {})
            if isinstance(oi_dict, dict):
                oi_chg = float(oi_dict.get(symbol, 0.0))
        if fr == 0.0 and hasattr(engine, "funding_rates"):
            fr_dict = getattr(engine, "funding_rates", {})
            if isinstance(fr_dict, dict):
                info = fr_dict.get(symbol, {})
                fr = float(info.get("fundingRate", 0.0) if isinstance(info, dict) else (info or 0.0))

    curr_row = decision_frame.iloc[-1]
    prev_row = decision_frame.iloc[-2] if len(decision_frame) >= 2 else curr_row
    signal_bar_timestamp = curr_row.get("timestamp")
    try:
        signal_bar_ms = int(
            float(signal_bar_timestamp) * 1000
            if float(signal_bar_timestamp) < 1e11
            else float(signal_bar_timestamp)
        )
    except (TypeError, ValueError, OverflowError):
        signal_bar_ms = None

    def audit_entry_block(gate: str, reason: str, side: Optional[str] = None, **details: Any) -> None:
        log_entry_gate(
            engine,
            symbol,
            side or "NONE",
            gate,
            reason,
            signal_bar_timestamp,
            gate=gate,
            **details,
        )

    def audit_entry_signal(side: str, source: str) -> None:
        from core.services.order_audit_trail import OrderAuditTrail

        signal_id = OrderAuditTrail.signal_id(symbol, side, signal_bar_ms)
        audited = getattr(engine, "_step4_audited_signal_ids", None)
        if not isinstance(audited, dict):
            audited = engine._step4_audited_signal_ids = {}
        key = (symbol, side)
        if audited.get(key) == signal_id:
            return
        OrderAuditTrail.record_signal_generated(
            symbol=symbol,
            side=side,
            price=float(quote),
            source=source,
            bar_timestamp=float(signal_bar_timestamp) if signal_bar_timestamp is not None else 0.0,
            signal_id=signal_id,
        )
        audited[key] = signal_id

    live_row = frame.iloc[-1]
    live_bar_open = float(
        live_row.get("open", curr_row.get("open", quote))
        if not bool(live_row.get("is_closed", False))
        else curr_row.get("open", quote)
    )
    last_closed_ts = int(getattr(sm, "last_closed_timestamp_ms", 0) or 0)
    now_ms = int(time.time() * 1000)
    same_bar_pivot_flip = bool(
        last_closed_ts > 0
        and (
            last_closed_ts // 60_000 == now_ms // 60_000
            or (now_ms - last_closed_ts) <= 120_000
        )
        and any(token in str(getattr(sm, "last_closed_reason", "")) for token in (
            "TRUE_PIVOT_MIDLINE_REVERSAL",
            "EXIT_BY_CONFIRMED_SWING_REVERSAL",
        ))
    )
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if lobster_5m_policy_enabled(symbol):
        # A normal, confirmed 5m reversal may flip on the same closed 1m bar,
        # but only after the opposite closed-bar entry funnel passes. Stops
        # and other exits keep the same-bar lock.
        same_bar_normal_5m_flip = bool(
            last_closed_ts > 0
            and (last_closed_ts // 60_000 == now_ms // 60_000 or now_ms - last_closed_ts <= 120_000)
            and str(getattr(sm, "last_closed_reason", "") or "").upper() in {
                "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
                "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
                "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
                "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
                "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
                "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
                "EXIT_BY_VERIFIED_OUTER_KC_PEAK",
                "EXIT_BY_VERIFIED_OUTER_KC_VALLEY",
            }
        )
        same_bar_pivot_flip = same_bar_normal_5m_flip
        if _lobster_same_bar_exit_lock(symbol, sm, current_bar_open_ms) and not same_bar_normal_5m_flip:
            logger.info(
                "STEP4_POST_EXIT_SAME_BAR_BLOCK symbol=%s reason=LOBSTER_SAME_1M_BAR_LOCK",
                symbol,
            )
            return
    if (last_closed_ts > 0
            and last_closed_ts // 60_000 == int(time.time() * 1000) // 60_000
            and not same_bar_pivot_flip):
        logger.info(
            "STEP4_POST_EXIT_SAME_BAR_BLOCK symbol=%s reason=%s",
            symbol, getattr(sm, "last_closed_reason", ""),
        )
        return

    from core.config import get_leverage
    entry_leverage = float(get_leverage(symbol) or 5)
    from core.config import PAPER_TRADING, PORT
    if PAPER_TRADING and PORT == 8006:
        from core.config import paper_8006_margin_budget

        account_balance = float(engine.account.get_wallet_balance())
        dynamic_notional = (
            paper_8006_margin_budget(account_balance) * entry_leverage
        )
    else:
        # Preserve existing tracker sizing for every other runtime.
        dynamic_notional = paper_tracker.calculate_order_notional(
            leverage=entry_leverage,
            order_fraction=0.90,
        )

    # 3a. 統一持倉來源：若 Step4 狀態機為空手，但 PaperAccount/交易所帳本仍有未平倉位，
    # 立即同步為 sm.current_position 並進入持倉出場/反手評估，避免 status=NONE 卻被跨帳本鎖死。
    now_ts = time.time()
    if sm.current_position is None:
        acct = getattr(engine, "account", None)
        acct_positions = getattr(acct, "positions", {}) if acct is not None else {}
        if isinstance(acct_positions, dict) and acct_positions:
            from core.symbol_aliases import to_canonical_display_symbol
            from core.models.trading_types import PositionSnapshot, PositionStatus
            target_sym = to_canonical_display_symbol(symbol)
            for p_sym, p_data in acct_positions.items():
                if not isinstance(p_data, dict):
                    continue
                if to_canonical_display_symbol(p_data.get("symbol") or p_sym) != target_sym:
                    continue
                p_qty = float(p_data.get("qty", p_data.get("amount", 0.0)) or 0.0)
                if abs(p_qty) <= 0.0:
                    continue
                p_side_raw = str(p_data.get("side") or ("LONG" if p_qty > 0 else "SHORT")).upper()
                p_side = Side.LONG if p_side_raw == "LONG" else Side.SHORT
                p_entry = float(p_data.get("entry_price") or p_data.get("avgPrice") or 0.0)
                p_open_raw = float(
                    p_data.get("open_timestamp_ms")
                    or p_data.get("open_timestamp")
                    or p_data.get("timestamp")
                    or (now_ts * 1000)
                )
                if not math.isfinite(p_open_raw) or p_open_raw <= 0:
                    p_open_raw = now_ts * 1000
                p_open_ts = int(p_open_raw * 1000.0 if p_open_raw < 1e11 else p_open_raw)
                entry_bar_ms = p_open_ts // 60_000 * 60_000
                position_id = str(p_data.get("position_id") or hashlib.sha256(
                    f"{target_sym}|{p_side.value}|{p_open_ts}|{p_entry:.12g}|{abs(p_qty):.12g}".encode()
                ).hexdigest())
                sm.current_position = PositionSnapshot(
                    symbol=symbol,
                    side=p_side,
                    status=PositionStatus.OPEN,
                    entry_price=p_entry,
                    qty=abs(p_qty),
                    leverage=entry_leverage,
                    open_timestamp_ms=p_open_ts,
                    extra={
                        "position_id": position_id,
                        "entry_candle_open_time_ms": entry_bar_ms,
                        "entry_reason": "MANUAL_OR_EXTERNAL_POSITION_SYNC",
                        "initial_margin": p_entry * abs(p_qty) / max(entry_leverage, 1.0),
                    },
                )
                sm.status = PositionStatus.OPEN
                _ensure_step4_position_identity(sm, paper_tracker, symbol, persist_enabled)
                logger.info(
                    "🔄 [STEP4_POSITION_SYNCED_FROM_ACCOUNT] symbol=%s side=%s entry_price=%.6f qty=%.4f",
                    symbol, p_side.value, p_entry, abs(p_qty),
                )
                break

    # 空倉評估進場時，將未收線即時 K 棒納入運算，避免死等 1m 收線而錯過最佳進場時機；
    # 持倉中則維持使用已收線 decision_frame 評估常規出場，防止被盤中毛刺洗出場。
    eval_df = decision_frame
    if (
        sm.current_position is None
        and quote > 0
        and len(frame) > len(decision_frame)
        and not bool(live_row.get("is_closed", True))
    ):
        live_copy = frame.copy()
        last_idx = live_copy.index[-1]
        live_copy.at[last_idx, "close"] = float(quote)
        if "high" in live_copy.columns:
            live_copy.at[last_idx, "high"] = max(float(live_copy.at[last_idx, "high"]), float(quote))
        if "low" in live_copy.columns:
            live_copy.at[last_idx, "low"] = min(float(live_copy.at[last_idx, "low"]), float(quote))
        eval_df = live_copy

    inp = StrategyInput(
        symbol=symbol,
        df=eval_df,
        close=float(curr_row.get("close", 0.0)),
        live_quote=float(quote),
        live_bar_open=live_bar_open,
        high=float(curr_row.get("high", 0.0)),
        low=float(curr_row.get("low", 0.0)),
        open=float(curr_row.get("open", 0.0)),
        ema20=float(curr_row.get("kc_middle", 0.0)),
        atr=float(curr_row.get("atr", 0.0)),
        ma5=float(curr_row.get("ma5", 0.0)),
        ma15=float(curr_row.get("ma15", 0.0)),
        prev_ma5=float(prev_row.get("ma5", 0.0)),
        prev_ma15=float(prev_row.get("ma15", 0.0)),
        oi_change_pct=oi_chg,
        funding_rate=fr,
        consecutive_losses=getattr(sm, "consecutive_losses", 0),
        cooldown_remaining_bars=(
            0 if same_bar_pivot_flip
            else getattr(sm, "cooldown_remaining_bars", 0)
        ),
        current_position=sm.current_position,
        amount_usdt=dynamic_notional,
        pivot_flip_side=(
            Side.SHORT if getattr(sm, "last_closed_side", None) in (Side.LONG, "LONG")
            else Side.LONG if getattr(sm, "last_closed_side", None) in (Side.SHORT, "SHORT")
            else None
        ) if same_bar_pivot_flip else None,
    )

    # 3b. 【第零優先級】黑天鵝物理熔斷層（最高權限，直接無視大週期 VETO 鎖）
    turbo_exit_evidence = None
    if (
        sm.current_position is not None
        and sm.current_position.is_active
        and quote > 0
        and not lobster_policy_active
    ):
        from core.services.exits.black_swan_protection import (
            activate_black_swan_cooldown,
            check_black_swan_protection,
        )

        pos_now = sm.current_position
        same_entry_bar = is_entry_candle_locked(pos_now, frame, now_ms)
        bs_res = check_black_swan_protection(
            position_side=pos_now.side.value,
            entry_price=float(pos_now.entry_price or 0.0),
            current_price=float(quote),
            df=frame,
            leverage=int(getattr(pos_now, "leverage", entry_leverage) or entry_leverage),
            single_candle_only=same_entry_bar,
        )
        if bs_res.get("triggered"):
            bs_reason = f"BLACK_SWAN_CIRCUIT_BREAKER {bs_res.get('reason', '')}"
            logger.critical(
                "🚨 [BLACK_SWAN_TRIGGERED] symbol=%s side=%s action=%s price=%.6f reason=%s",
                symbol, pos_now.side.value, bs_res.get("action"), quote, bs_reason,
            )
            bs_intent = TradeIntent(
                intent_type=IntentType.CLOSE_ALL,
                symbol=symbol,
                side=pos_now.side,
                price=float(quote),
                close_ratio=1.0,
                reason=bs_reason,
            )
            sm.on_close_initiated()
            bs_exec = await gateway.execute_intent(bs_intent, position=pos_now, current_price=float(quote))
            if bs_exec.success:
                diff = (
                    (float(quote) - pos_now.entry_price)
                    if pos_now.side == Side.LONG
                    else (pos_now.entry_price - float(quote))
                )
                bs_pnl = diff * pos_now.qty
                paper_tracker.on_realized_pnl(
                    symbol=symbol,
                    side=pos_now.side.value,
                    entry_price=pos_now.entry_price,
                    exit_price=float(quote),
                    qty=pos_now.qty,
                    realized_pnl=bs_pnl,
                    reason=bs_reason,
                    extra={
                        "action": "CLOSE_ALL",
                        "black_swan": True,
                        "open_timestamp_ms": pos_now.open_timestamp_ms,
                    },
                    close_fee=pos_now.qty * float(quote) * TAKER_FEE_RATE,
                    position_id=(pos_now.extra or {}).get("position_id"),
                    trade_uid=(
                        f"{pos_now.extra['position_id']}:CLOSE"
                        if (pos_now.extra or {}).get("position_id") else None
                    ),
                )
                sm.on_close_completed(realized_pnl=bs_pnl, reason=bs_reason)
                exec_guard.record_close(pos_now.side.value)
                sm._last_exit_was_waterfall = True
                sm._waterfall_bar_ms = current_bar_open_ms
                _sync_step4_account_after_close(
                    engine,
                    paper_tracker,
                    symbol,
                    str((pos_now.extra or {}).get("position_uid") or (pos_now.extra or {}).get("position_id") or ""),
                    pos_now.side.value,
                    persist=persist_enabled,
                )
                activate_black_swan_cooldown(
                    sm, getattr(engine, "account", None), symbol,
                    cooldown_sec=int(bs_res.get("cooldown_sec", 300)),
                )
                if persist_enabled:
                    sm.save()
            else:
                if _order_result_requires_reconciliation(bs_exec):
                    _mark_execution_reconciliation_required(
                        sm, getattr(engine, "account", None), symbol, bs_exec,
                        persist_enabled,
                    )
                else:
                    sm.status = PositionStatus.OPEN
                    pos_now.status = PositionStatus.OPEN
            return

        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if not lobster_5m_policy_enabled(symbol):
            turbo_exit_evidence = _update_step4_turbo_peak_trailing(
                sm, pos_now, frame, float(quote), symbol,
                getattr(engine, "account", None), persist_enabled,
            )

        if same_entry_bar and lobster_5m_policy_enabled(symbol):
            logger.info(
                "LOBSTER_SAME_1M_ENTRY_CANDLE_EXIT_LOCK symbol=%s side=%s entry_bar_ms=%s current_bar_ms=%s",
                symbol,
                pos_now.side.value,
                (pos_now.extra or {}).get("entry_candle_open_time_ms"),
                current_bar_open_ms,
            )
            return

        if same_entry_bar:
            same_bar_exit_reason = (
                "TURBO_PEAK_TRAILING_EXIT"
                if turbo_exit_evidence else
                _update_step4_net_lock(sm, pos_now, frame, float(quote), persist_enabled)
            )
            if same_bar_exit_reason:
                # The same-bar guard suppresses ordinary candle exits only.
                # Position-level Turbo and net-ROE locks are independent exits.
                logger.warning(
                    "STEP4_SAME_BAR_PROFIT_LOCK_BYPASS symbol=%s side=%s reason=%s",
                    symbol, pos_now.side.value, same_bar_exit_reason,
                )
            else:
                logger.info(
                    "STEP4_SAME_BAR_EXIT_LOCK symbol=%s side=%s entry_bar_ms=%s current_bar_ms=%s",
                    symbol,
                    pos_now.side.value,
                    (pos_now.extra or {}).get("entry_candle_open_time_ms"),
                    current_bar_open_ms,
                )
                return

    # 4. 產生決策意圖 TradeIntent
    _tick_pos = sm.current_position
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    if (
        _tick_pos is not None and _tick_pos.is_active and quote > 0
        and not lobster_5m_policy_enabled(symbol)
    ):
        # ── [PEAK_NET_ROE 追蹤] 每次 quote 更新時，更新持倉的 peak_net_roe ──
        try:
            if isinstance(_tick_pos.extra, dict):
                _ep = float(_tick_pos.entry_price or 0)
                _lev = int(getattr(_tick_pos, "leverage", entry_leverage) or entry_leverage)
                _fee_rate = 0.0005  # 雙邊手續費
                _gross_pct = (
                    (float(quote) - _ep) / _ep * _lev
                    if _tick_pos.side.value == "LONG"
                    else (_ep - float(quote)) / _ep * _lev
                )
                _net_pct = _gross_pct - _fee_rate * 2 * _lev
                _net_pct_rounded = round(_net_pct * 100, 4)
                _old_peak = float(_tick_pos.extra.get("peak_net_roe", 0.0) or 0.0)
                if _net_pct_rounded > _old_peak:
                    _tick_pos.extra["peak_net_roe"] = _net_pct_rounded
                    logger.debug(
                        "📈 [PEAK_NET_ROE_UPDATE] symbol=%s side=%s peak=%.2f%%",
                        symbol, _tick_pos.side.value, _net_pct_rounded,
                    )
                    if persist_enabled:
                        sm.save()
        except Exception as _pnl_err:
            logger.debug("PEAK_NET_ROE_UPDATE_ERR symbol=%s err=%s", symbol, _pnl_err)

    position_before = sm.current_position
    extrema_before = None
    if position_before is not None:
        extrema_before = (
            float(position_before.extra.get("highest_price", 0.0) or 0.0),
            float(position_before.extra.get("lowest_price", 0.0) or 0.0),
        )
    # 確保 5m / 15m 大週期 DataFrame 掛載於 frame.attrs，供所有 Gate 使用
    _acct_ref = getattr(engine, "account", None)
    _attrs_now = getattr(frame, "attrs", None)
    if isinstance(_attrs_now, dict):
        if _attrs_now.get("df_5m") is None and _acct_ref is not None:
            _c5 = (getattr(_acct_ref, "_macro_trend_frame_5m", {}) or {}).get(symbol)
            if _c5 is not None:
                _attrs_now["df_5m"] = _c5
        if _attrs_now.get("df_15m") is None and _acct_ref is not None:
            _c15 = (getattr(_acct_ref, "_macro_trend_frame_15m", {}) or {}).get(symbol)
            if _c15 is not None:
                _attrs_now["df_15m"] = _c15

    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    lobster_enabled = lobster_5m_policy_enabled(symbol)
    intent = (
        TradeIntent(IntentType.NONE, symbol=symbol, reason="LOBSTER_5M_STATE_MACHINE_ONLY")
        if lobster_enabled else strategy.evaluate(strategy_input=inp)
    )
    _entry_quote_timestamps = getattr(engine, "_channel_entry_quote_times", {})
    _entry_quote_timestamp = (
        _entry_quote_timestamps.get(symbol)
        if isinstance(_entry_quote_timestamps, dict) else None
    )
    if _entry_quote_timestamp is None and isinstance(_entry_quote_timestamps, dict):
        _entry_quote_timestamp = _entry_quote_timestamps.get(
            to_binance_usdm_symbol(symbol),
        )
    lobster_policy_active, lobster_policy_intent = _lobster_5m_position_policy_intent(
        engine, symbol, position_before, frame, float(quote), intent,
        persist_enabled, state_machine=sm,
        quote_timestamp=_entry_quote_timestamp,
        amount_usdt=dynamic_notional,
    )
    paper_core_three_line_entry = False
    paper_core_signal = None
    is_pivot_flip_signal = False
    is_htf_only_entry = False
    is_lobster_mapped_turn_entry = False
    is_lobster_5m_state_entry = False
    lobster_post_exit_reversal_ready = False
    post_exit_5m_long_evidence = None

    if position_before is None and not lobster_policy_active:
        try:
            from core.services.post_exit_reentry_guard import (
                evaluate_post_short_close_5m_long_gate,
            )

            _entry_attrs = getattr(frame, "attrs", {}) or {}
            _short_to_long_ok, _, _short_to_long_details = (
                evaluate_post_short_close_5m_long_gate(
                    closed_side=getattr(sm, "last_closed_side", None),
                    exit_reason=getattr(sm, "last_closed_reason", ""),
                    exit_timestamp_ms=getattr(sm, "last_closed_timestamp_ms", 0),
                    exit_5m_bar_ms=getattr(sm, "last_exit_5m_bar_ms", 0),
                    frame_1m=frame,
                    frame_5m=_entry_attrs.get("df_5m"),
                    quote=quote,
                )
            )
            if _short_to_long_ok:
                post_exit_5m_long_evidence = {
                    **_short_to_long_details,
                    "exit_side": "SHORT",
                    "exit_reason": str(getattr(sm, "last_closed_reason", "") or ""),
                    "exit_timestamp_ms": int(
                        getattr(sm, "last_closed_timestamp_ms", 0) or 0
                    ),
                    "exit_5m_bar_ms": int(
                        getattr(sm, "last_exit_5m_bar_ms", 0) or 0
                    ),
                }
        except (AttributeError, TypeError, ValueError, OverflowError):
            post_exit_5m_long_evidence = None

    if lobster_policy_active:
        intent = lobster_policy_intent
        is_lobster_5m_state_entry = bool(
            intent.is_open
            and (getattr(intent, "extra", None) or {}).get("lobster_5m_state_entry", {}).get("valid")
        )
    elif position_before is None and not lobster_policy_active:
        # ── [HTF-ONLY ENTRY] 全面停用 1m/3m 小週期開倉（含 1m strategy / 1m三線 / 1m破位 / 1m反轉 / 3m雙向引擎）──
        # 僅在大週期 (5m/15m) 趨勢開始或明確確立時才允許開倉
        from core.gates.htf_trend_lock import evaluate_htf_only_entry

        _attrs_entry = getattr(frame, "attrs", {}) or {}
        _entry_quote_timestamps = getattr(engine, "_channel_entry_quote_times", {})
        _entry_quote_timestamp = (
            _entry_quote_timestamps.get(symbol)
            if isinstance(_entry_quote_timestamps, dict) else None
        )
        if _entry_quote_timestamp is None and isinstance(_entry_quote_timestamps, dict):
            _entry_quote_timestamp = _entry_quote_timestamps.get(
                to_binance_usdm_symbol(symbol),
            )
        _htf_side, _htf_entry_reason, _htf_entry_det = evaluate_htf_only_entry(
            frame,
            frame_5m=_attrs_entry.get("df_5m"),
            frame_15m=_attrs_entry.get("df_15m"),
            quote=float(quote),
            quote_timestamp=_entry_quote_timestamp,
            symbol=symbol,
        )
        if _htf_side in ("LONG", "SHORT"):
            # 1m 濾網：開多時 1m 紅K或 1m 中軌向下禁止開多；開空時 1m 綠K或 1m 中軌向上禁止開空
            _ltf_block_reason = None
            try:
                from core.services.candle_data import confirmed_kc_midline_slope
                _kc_slope_1m = confirmed_kc_midline_slope(frame)
                _live_open_1m = float(frame.iloc[-1]["open"]) if frame is not None and len(frame) > 0 else 0.0
                if _htf_side == "LONG":
                    if _live_open_1m > 0 and float(quote) < _live_open_1m:
                        _ltf_block_reason = "BLOCKED_LONG_ON_1M_RED_CANDLE"
                    elif _kc_slope_1m is not None and _kc_slope_1m < 0:
                        _ltf_block_reason = "BLOCKED_LONG_ON_1M_KC_MID_DOWN"
                elif _htf_side == "SHORT":
                    if _live_open_1m > 0 and float(quote) > _live_open_1m:
                        _ltf_block_reason = "BLOCKED_SHORT_ON_1M_GREEN_CANDLE"
                    elif _kc_slope_1m is not None and _kc_slope_1m > 0:
                        _ltf_block_reason = "BLOCKED_SHORT_ON_1M_KC_MID_UP"
            except Exception:
                pass

            if (
                _ltf_block_reason
                and not lobster_5m_policy_enabled(symbol)
                and post_exit_5m_long_evidence is None
            ):
                logger.info(
                    "🛡️ [HTF_ONLY_ENTRY_BLOCKED_BY_1M_FILTER] symbol=%s side=%s reason=%s quote=%.6f",
                    symbol,
                    _htf_side,
                    _ltf_block_reason,
                    float(quote),
                )
                _htf_side = None

        if _htf_side in ("LONG", "SHORT"):
            cand_side_enum = Side(_htf_side)
            indicators = dict(getattr(intent, "indicators", {}) or {})
            indicators["htf_only_entry"] = _htf_entry_det
            indicators["ltf_observation"] = {
                "intent": getattr(getattr(intent, "intent_type", None), "value", "NONE"),
                "side": getattr(getattr(intent, "side", None), "value", None),
                "reason": str(getattr(intent, "reason", "") or ""),
            }
            logger.info(
                "HTF_ONLY_ENTRY_AUTHORIZED symbol=%s side=%s "
                "ltf_intent=%s ltf_side=%s reason=%s",
                symbol,
                _htf_side,
                indicators["ltf_observation"]["intent"],
                indicators["ltf_observation"]["side"] or "NONE",
                _htf_entry_reason,
            )
            intent = TradeIntent(
                intent_type=(IntentType.OPEN_LONG if cand_side_enum == Side.LONG else IntentType.OPEN_SHORT),
                symbol=symbol,
                side=cand_side_enum,
                price=quote,
                amount_usdt=dynamic_notional,
                indicators=indicators,
                reason=f"HTF_ONLY_{_htf_side}:{_htf_entry_reason}",
                extra={
                    "entry_type": "HTF_ONLY_ENTRY",
                    "entry_authority": "HTF_ONLY",
                    "htf_only": True,
                    "lobster_mapped_5m_turn": {
                        **_htf_entry_det,
                        "valid": True,
                        "kc_middle_1m": (
                            float(frame.iloc[-1].get("kc_middle"))
                            if "kc_middle" in frame.columns and len(frame) > 0
                            else float(_htf_entry_det.get("kc_middle", 0.0))
                        ),
                        "kc_middle_5m": float(_htf_entry_det.get("kc_middle", 0.0)),
                        "kc_upper_5m": float(_htf_entry_det.get("kc_upper", 0.0)),
                        "kc_lower_5m": float(_htf_entry_det.get("kc_lower", 0.0)),
                        "atr_5m": float(_htf_entry_det.get("atr", 0.0)),
                    },
                    "lobster_dual_track_entry": {**_htf_entry_det, "valid": True},
                    "raw_df": frame,
                    "frame_5m": _attrs_entry.get("df_5m"),
                    "frame_15m": _attrs_entry.get("df_15m"),
                    "current_price": float(quote),
                    "quote_timestamp": _entry_quote_timestamp,
                },
            )
            paper_core_three_line_entry = True
            is_htf_only_entry = True
            is_lobster_mapped_turn_entry = (
                str(_htf_entry_reason or "").startswith("LOBSTER_TRACK_")
            )
        else:
            intent = TradeIntent(
                IntentType.NONE,
                symbol=symbol,
                reason=str(_htf_entry_reason or "BLOCKED_HTF_ONLY_NO_SIGNAL"),
                indicators=dict(getattr(intent, "indicators", {}) or {}),
            )
            audit_entry_block(
                "HTF_ONLY_ENTRY",
                str(_htf_entry_reason or "BLOCKED_HTF_ONLY_NO_SIGNAL"),
                _htf_side or "NONE",
                entry_details=_htf_entry_det,
            )

    if position_before is None and not lobster_policy_active and post_exit_5m_long_evidence is not None:
        if not (intent.is_open and intent.side == Side.LONG):
            from core.gates.htf_trend_lock import evaluate_htf_only_entry

            _attrs_entry = getattr(frame, "attrs", {}) or {}
            _fallback_side, _fallback_reason, _fallback_details = (
                evaluate_htf_only_entry(
                    frame,
                    frame_5m=_attrs_entry.get("df_5m"),
                    frame_15m=_attrs_entry.get("df_15m"),
                    quote=float(quote),
                    quote_timestamp=_entry_quote_timestamp,
                    symbol=symbol,
                )
            )
            if _fallback_side != "LONG":
                logger.info(
                    "POST_SHORT_5M_LONG_HTF_GATE_BLOCKED symbol=%s reason=%s",
                    symbol, _fallback_reason,
                )
                intent = TradeIntent(
                    IntentType.NONE,
                    symbol=symbol,
                    reason=str(_fallback_reason or "BLOCKED_POST_SHORT_5M_LONG_HTF_GATE"),
                    indicators=dict(getattr(intent, "indicators", {}) or {}),
                )
            else:
                intent = TradeIntent(
                    intent_type=IntentType.OPEN_LONG,
                    symbol=symbol,
                    side=Side.LONG,
                    price=quote,
                    amount_usdt=dynamic_notional,
                    indicators={
                        **dict(getattr(intent, "indicators", {}) or {}),
                        "htf_only_entry": _fallback_details,
                    },
                    reason=f"HTF_POST_EXIT_SHORT_TO_LONG_5M:{_fallback_reason}",
                    extra={
                        "entry_type": "HTF_ONLY_ENTRY",
                        "entry_authority": "HTF_ONLY",
                        "htf_only": True,
                        "raw_df": frame,
                        "frame_5m": _attrs_entry.get("df_5m"),
                        "frame_15m": _attrs_entry.get("df_15m"),
                        "current_price": float(quote),
                        "quote_timestamp": _entry_quote_timestamp,
                        "closed_bar_timestamp": post_exit_5m_long_evidence["bar_5m_ms"],
                        "channel_confirmation_bar_id": post_exit_5m_long_evidence["bar_5m_ms"],
                    },
                )
                is_htf_only_entry = True
                paper_core_three_line_entry = True
                is_lobster_mapped_turn_entry = False

        if intent.is_open and intent.side == Side.LONG:
            intent.extra = dict(getattr(intent, "extra", {}) or {})
            intent.extra.update({
                "post_exit_5m_short_to_long": post_exit_5m_long_evidence,
                "closed_bar_timestamp": post_exit_5m_long_evidence["bar_5m_ms"],
                "channel_confirmation_bar_id": post_exit_5m_long_evidence["bar_5m_ms"],
                "raw_df": frame,
                "frame_5m": (getattr(frame, "attrs", {}) or {}).get("df_5m"),
                "frame_15m": (getattr(frame, "attrs", {}) or {}).get("df_15m"),
                "quote_timestamp": _entry_quote_timestamp,
            })
            is_htf_only_entry = True
            paper_core_three_line_entry = True
            is_lobster_mapped_turn_entry = False

    if intent.is_open and is_htf_only_entry:
        if isinstance(getattr(engine, "account", None), PaperAccount):
            from core.services.paper_entry_guard import paper_entry_precondition

            chop_allowed, chop_reason = paper_entry_precondition(frame)
            if not chop_allowed:
                audit_entry_block(
                    "PAPER_ENTRY_CHOP",
                    str(chop_reason),
                    intent.side.value if intent.side else "NONE",
                )
                intent = TradeIntent(
                    IntentType.NONE, symbol=symbol, reason=str(chop_reason),
                )
                is_htf_only_entry = False
                paper_core_three_line_entry = False

    if intent.is_open and is_htf_only_entry:
        from core.gates.htf_trend_lock import evaluate_5m_cycle_start_entry_window

        _entry_attrs = getattr(frame, "attrs", {}) or {}
        _window_ok, _window_reason, _window_details = (
            evaluate_5m_cycle_start_entry_window(
                frame,
                _entry_attrs.get("df_5m"),
                side=intent.side.value if intent.side else "",
                quote_timestamp=_entry_quote_timestamp,
            )
        )
        if not _window_ok:
            audit_entry_block(
                "HTF_5M_ENTRY_WINDOW",
                _window_reason,
                intent.side.value if intent.side else "NONE",
                entry_details=_window_details,
            )
            intent = TradeIntent(
                IntentType.NONE, symbol=symbol, reason=_window_reason,
                indicators={"5m_entry_window": _window_details},
            )
            is_htf_only_entry = False
            paper_core_three_line_entry = False
            is_lobster_mapped_turn_entry = False

    if intent.is_open:
        audit_entry_signal(
            intent.side.value if intent.side else "NONE",
            str(intent.reason or "STEP4_ENTRY_SIGNAL"),
        )
    elif position_before is None and intent.reason:
        audit_entry_block(
            "STEP4_SIGNAL_EVAL",
            str(intent.reason),
            intent.side.value if intent.side else "NONE",
        )
    if (
        is_paper_account and intent.is_open and not is_pivot_flip_signal
        and not is_lobster_mapped_turn_entry and not is_lobster_5m_state_entry
    ):
        # ── [HTF_REGIME_GATE] 大週期三態分類一票否決（CHOP/逆勢/天花板追多/地板追空）──
        try:
            from core.gates.htf_regime_gate import evaluate_htf_regime_entry_gate
            attrs_htf_rg = getattr(frame, "attrs", {}) or {}
            _rg_ok, _rg_reason, _rg_det = evaluate_htf_regime_entry_gate(
                side=intent.side.value if intent.side else "",
                df_15m=attrs_htf_rg.get("df_15m"),
                df_5m=attrs_htf_rg.get("df_5m"),
                df_1m=frame,
                current_price=float(quote),
                symbol=symbol,
                current_price_timestamp=_entry_quote_timestamp,
            )
            if not _rg_ok:
                audit_entry_block(
                    "HTF_REGIME",
                    str(_rg_reason),
                    intent.side.value if intent.side else "NONE",
                    gate_details=_rg_det,
                )
                logger.info(
                    "🚫 [HTF_REGIME_GATE_VETO] symbol=%s side=%s reason=%s",
                    symbol, intent.side.value if intent.side else "", _rg_reason,
                )
                return
        except Exception as _rg_err:
            logger.debug("HTF_REGIME_GATE_ERR symbol=%s err=%s", symbol, _rg_err)

        if not is_htf_only_entry:
            from core.services.paper_dual_trend_policy import paper_entry_problem

            trend_problem = paper_entry_problem(
                frame,
                intent.side,
                quote=quote,
                account=getattr(engine, "account", None),
                htf_trend=curr_macro_trend,
                last_closed_side=getattr(sm, "last_closed_side", None),
                last_closed_timestamp_ms=getattr(sm, "last_closed_timestamp_ms", None),
            )
            if trend_problem:
                audit_entry_block(
                    "PAPER_HTF_TREND",
                    str(trend_problem),
                    intent.side.value if intent.side else "NONE",
                )
                logger.info(
                    "🛡️ [STEP4_PAPER_TREND_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                    symbol, intent.side.value if intent.side else "", trend_problem,
                )
                return
        if not math.isfinite(float(inp.atr)) or float(inp.atr) <= 0:
            audit_entry_block(
                "ENTRY_DATA",
                "ENTRY_ATR_INVALID",
                intent.side.value if intent.side else "NONE",
            )
            logger.info(
                "🛡️ [STEP4_PAPER_TREND_ENTRY_BLOCKED] symbol=%s side=%s reason=ENTRY_ATR_INVALID",
                symbol, intent.side.value if intent.side else "",
            )
            return
        from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
        frozen_atr = float(inp.atr)
        if POSITION_HARD_STOPS_ENABLED and not lobster_policy_active:
            # 依 AGENTS.md 規格：硬止損為 -3.0 ATR 或 -2.0% 價格距離，嚴禁 1.5 ATR 緊止損導致正常回踩被誤洗
            hard_stop_dist = max(3.0 * frozen_atr, quote * 0.015)
            hard_stop_dist = min(hard_stop_dist, quote * 0.02)
            if intent.suggested_sl_price is not None and intent.suggested_sl_price > 0 and math.isfinite(intent.suggested_sl_price):
                intent.suggested_sl_price = (
                    min(intent.suggested_sl_price, quote - hard_stop_dist)
                    if intent.side == Side.LONG
                    else max(intent.suggested_sl_price, quote + hard_stop_dist)
                )
            else:
                intent.suggested_sl_price = (
                    quote - hard_stop_dist
                    if intent.side == Side.LONG else quote + hard_stop_dist
                )
            if not math.isfinite(intent.suggested_sl_price) or intent.suggested_sl_price <= 0:
                audit_entry_block(
                    "ENTRY_RISK",
                    "INITIAL_ATR_STOP_INVALID",
                    intent.side.value if intent.side else "NONE",
                )
                logger.info(
                    "🛡️ [STEP4_PAPER_TREND_ENTRY_BLOCKED] symbol=%s side=%s reason=INITIAL_ATR_STOP_INVALID",
                    symbol, intent.side.value if intent.side else "",
                )
                return
        else:
            hard_stop_dist = 0.0
            intent.suggested_sl_price = 0.0
        intent.extra.update({
            "entry_atr": frozen_atr,
            "signal_atr": frozen_atr,
            "initial_sl": (
                intent.suggested_sl_price
                if POSITION_HARD_STOPS_ENABLED and not lobster_policy_active
                else None
            ),
            "initial_risk": hard_stop_dist,
        })
    elif position_before is not None and lobster_policy_active:
        # The LOBSTER policy above has already chosen HOLD, mapped-midline
        # reversal close. Do not let generic V-pivot, waterfall, staged-profit,
        # MA, or HTF exits replace that decision.
        pass
    elif not is_paper_account and position_before is not None:
        from core.gates.htf_trend_lock import has_htf_trend_data, htf_cycle_ended_evidence
        from core.gates.true_pivot_gate import is_urgent_safety_exit_reason
        if turbo_exit_evidence:
            intent = TradeIntent(
                intent_type=IntentType.CLOSE_ALL,
                symbol=symbol,
                side=position_before.side,
                price=float(quote),
                reason="TURBO_PEAK_TRAILING_EXIT",
                extra={"turbo_peak_trailing": turbo_exit_evidence},
            )
        intent_is_urgent_exit = (
            bool(turbo_exit_evidence)
            or (intent.is_close and is_urgent_safety_exit_reason(intent.reason))
        )
        if intent_is_urgent_exit:
            pass
        elif has_htf_trend_data(frame) and htf_cycle_ended_evidence(frame, position_before.side.value) is not None:
            intent = TradeIntent(
                intent_type=IntentType.CLOSE_ALL,
                symbol=symbol,
                side=position_before.side,
                price=quote,
                reason="EXIT_BY_HTF_CYCLE_END",
            )
        elif intent.is_open:
            intent = TradeIntent(
                IntentType.NONE,
                symbol=symbol,
                reason="STATE_A_HOLD_NO_PYRAMID",
            )
        elif intent.is_close:
            if not is_urgent_safety_exit_reason(intent.reason):
                logger.info(
                    "🛡️ [ORDINARY_EXIT_1M_DISABLED] symbol=%s side=%s blocked_1m_reason=%s",
                    symbol, position_before.side.value, intent.reason,
                )
                intent = TradeIntent(IntentType.NONE, symbol=symbol)
    elif is_paper_account and position_before is not None:
        from core.services.exits.htf_only_exit import evaluate_htf_only_ordinary_exit
        from core.services.paper_dual_trend_policy import paper_exit_reason

        # 無論 HTF 是否對齊，持倉期間必須隨時更新並檢查 Net ROI 動態鎖利（Phase 3.1）
        staged_lock_reason = _update_step4_net_lock(
            sm, position_before, frame, float(quote), persist_enabled,
        )
        if turbo_exit_evidence:
            staged_lock_reason = "TURBO_PEAK_TRAILING_EXIT"
            logger.warning(
                "STEP4_TURBO_EXIT_AUTHORIZED symbol=%s side=%s details=%s",
                symbol, position_before.side.value, turbo_exit_evidence,
            )
        from core.gates.true_pivot_gate import is_urgent_safety_exit_reason
        if intent.is_close and is_urgent_safety_exit_reason(intent.reason):
            staged_lock_reason = str(intent.reason)

        # ── [HTF_CYCLE_EXIT] 大週期結束檢查（比 htf_only_exit 更早、更敏感）──
        # 只要 htf_cycle_ended_evidence() 返回非 None（FLAT 或反轉），即放行平倉
        htf_cycle_exit_ok = False
        htf_cycle_exit_reason = ""
        if not staged_lock_reason:
            try:
                from core.services.exits.htf_cycle_exit_gate import evaluate_htf_cycle_ended_exit
                attrs_htf = getattr(frame, "attrs", {}) or {}
                _hce_ok, _hce_reason, _hce_det = evaluate_htf_cycle_ended_exit(
                    position_before.to_dict(),
                    frame,
                    frame_5m=attrs_htf.get("df_5m"),
                    frame_15m=attrs_htf.get("df_15m"),
                )
                if _hce_ok:
                    htf_cycle_exit_ok = True
                    htf_cycle_exit_reason = _hce_reason
                    # 若是大週期反轉，標記供後續反手評估（需重新驗證開倉條件，不直接反手）
                    if _hce_det.get("allow_reversal_check"):
                        if hasattr(sm, "_htf_reversal_candidate"):
                            sm._htf_reversal_candidate = _hce_det.get("opposite_side_candidate")
            except Exception as _hce_err:
                logger.debug("HTF_CYCLE_EXIT_ERR symbol=%s err=%s", symbol, _hce_err)

        # ── [HTF_TWO_STAGE_EXIT] 5M / 15M 兩階段趨勢衰竭與反轉平倉（先於嚴格 htf_only_exit，不要求 15M 完全反向排列）──
        htf_two_stage_ok = False
        htf_two_stage_reason = ""
        if not staged_lock_reason and not htf_cycle_exit_ok:
            try:
                from core.services.exits.htf_two_stage_exit import evaluate_htf_two_stage_exit
                attrs_ts = getattr(frame, "attrs", {}) or {}
                _ts_ok, _ts_reason, _ts_det = evaluate_htf_two_stage_exit(
                    position_before.to_dict(),
                    frame,
                    frame_5m=attrs_ts.get("df_5m"),
                    frame_15m=attrs_ts.get("df_15m"),
                )
                exit_stage = str(_ts_det.get("stage") or "EXIT_WATCH")
                if isinstance(position_before.extra, dict):
                    state_update = {
                        "htf_exit_state": exit_stage,
                        "htf_exit_reason": str(_ts_reason or ""),
                        "htf_exit_5m_bar_timestamp": _ts_det.get("5m_bar_timestamp"),
                    }
                    if any(position_before.extra.get(key) != value for key, value in state_update.items()):
                        position_before.extra.update(state_update)
                        if persist_enabled:
                            sm.save()
                if _ts_ok:
                    htf_two_stage_ok = True
                    htf_two_stage_reason = _ts_reason
            except Exception as _ts_err:
                logger.debug("HTF_TWO_STAGE_EXIT_ERR symbol=%s err=%s", symbol, _ts_err)

        htf_exit_ok, htf_exit_reason, _ = (
            (False, "", {})
            if (staged_lock_reason or htf_cycle_exit_ok or htf_two_stage_ok)
            else evaluate_htf_only_ordinary_exit(
                position_before.to_dict(), frame, now_ms=now_ms,
            )
        )
        authorized_exit = (
            staged_lock_reason
            or (htf_cycle_exit_reason if htf_cycle_exit_ok else None)
            or (htf_two_stage_reason if htf_two_stage_ok else None)
            or (htf_exit_reason if htf_exit_ok else None)
        )

        # ── [HTF_REGIME_EXIT] 大週期三態明確反轉 → 平倉 ──
        _rg_state_now = None
        try:
            from core.gates.htf_regime_gate import classify_htf_three_state
            attrs_htf_r = getattr(frame, "attrs", {}) or {}
            _rg_state_now, _, _ = classify_htf_three_state(
                attrs_htf_r.get("df_15m"),
                attrs_htf_r.get("df_5m"),
                frame,
                symbol=symbol,
            )
            if not authorized_exit:
                from core.symbol_aliases import is_lobster_symbol
                if (
                    (position_before.side == Side.LONG and _rg_state_now == "BEARISH")
                    or (position_before.side == Side.SHORT and _rg_state_now == "BULLISH")
                ):
                    authorized_exit = (
                        "EXIT_BY_HTF_REGIME_REVERSAL"
                    )
                elif _rg_state_now == "NEUTRAL" and is_lobster_symbol(symbol):
                    logger.info(
                        "STEP4_HTF_NEUTRAL_HOLD symbol=%s side=%s reason=WAIT_FOR_CONFIRMED_HTF_REVERSAL",
                        symbol, position_before.side.value,
                    )
        except Exception as _rg_exit_err:
            logger.debug("HTF_REGIME_EXIT_ERR symbol=%s err=%s", symbol, _rg_exit_err)

        if not authorized_exit:
            # 仍保留 paper_exit_reason 的硬止損檢查（不經 1M）
            legacy_exit = paper_exit_reason(
                position_before.to_dict(), frame, quote, include_profit_lock=False,
            )
            if legacy_exit == "EXIT_BY_FROZEN_1_5_ATR_HARD_STOP":
                authorized_exit = legacy_exit
        from core.gates.true_pivot_gate import (
            close_5m_pivot_authority,
            is_urgent_safety_exit_reason,
        )
        pivot_ok, pivot_reason, pivot_details = close_5m_pivot_authority(
            frame,
            position_before.side.value,
            position=position_before,
            frame_5m=(getattr(frame, "attrs", {}) or {}).get("df_5m"),
            frame_15m=(getattr(frame, "attrs", {}) or {}).get("df_15m"),
        )
        from core.services.exits.authorized_position_exit import htf_cycle_exit_block_reason
        from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
        lock_exit_authorized = is_profit_lock_reason(authorized_exit)
        htf_direction_unchanged = (
            (position_before.side == Side.LONG and _rg_state_now == "BULLISH")
            or (position_before.side == Side.SHORT and _rg_state_now == "BEARISH")
        )
        if lock_exit_authorized:
            logger.info(
                "STEP4_NET_ROI_LOCK_EXIT_AUTHORIZED symbol=%s side=%s reason=%s",
                symbol, position_before.side.value, authorized_exit,
            )
        elif is_urgent_safety_exit_reason(authorized_exit):
            pass
        elif htf_direction_unchanged:
            if authorized_exit or pivot_ok:
                logger.info(
                    "STEP4_HTF_DIRECTION_UNCHANGED_HOLD symbol=%s side=%s htf_state=%s blocked_reason=%s",
                    symbol, position_before.side.value, _rg_state_now, authorized_exit or pivot_reason,
                )
            authorized_exit = None
        elif _rg_state_now is not None and (
            (position_before.side == Side.LONG and _rg_state_now != "BULLISH")
            or (position_before.side == Side.SHORT and _rg_state_now != "BEARISH")
        ) and __import__("core.symbol_aliases", fromlist=["is_lobster_symbol"]).is_lobster_symbol(symbol):
            authorized_exit = authorized_exit or "EXIT_BY_HTF_5M_MIDLINE_REVERSAL"
            logger.info(
                "STEP4_5M_MIDLINE_ENDED_EXIT_AUTHORIZED symbol=%s side=%s htf_state=%s reason=%s",
                symbol, position_before.side.value, _rg_state_now, authorized_exit,
            )
        elif authorized_exit != "EXIT_BY_HTF_5M_MIDLINE_REVERSAL":
            if pivot_ok:
                authorized_exit = pivot_reason
                logger.info(
                    "STEP4_5M_TRUE_PIVOT_EXIT_AUTHORIZED symbol=%s side=%s reason=%s pivot=%s",
                    symbol, position_before.side.value, pivot_reason, pivot_details,
                )
            elif htf_two_stage_ok:
                logger.info(
                    "STEP4_5M_STRUCTURE_REVERSAL_EXIT_AUTHORIZED symbol=%s side=%s reason=%s",
                    symbol, position_before.side.value, htf_two_stage_reason,
                )
            else:
                try:
                    from core.gateway.order_gateway import is_live_trading_allowed
                    if not is_live_trading_allowed():
                        from core.gates.true_pivot_gate import close_5m_pivot_authority
                        attrs_pivot = getattr(frame, "attrs", {}) or {}
                        pivot_ok, pivot_reason, pivot_details = close_5m_pivot_authority(
                            frame,
                            position_before.side.value,
                            position=position_before,
                            frame_5m=attrs_pivot.get("df_5m"),
                            frame_15m=attrs_pivot.get("df_15m"),
                        )
                        if pivot_ok:
                            authorized_exit = pivot_reason
                            sm.on_close_completed(
                                realized_pnl=0.0,
                                reason=pivot_reason,
                                exit_price=float(quote),
                            )
                            if persist_enabled:
                                sm.save()
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                    pass

                if authorized_exit:
                    logger.info(
                        "STEP4_ORDINARY_EXIT_WAITING_5M_TRUE_PIVOT "
                        "symbol=%s side=%s reason=%s pivot_veto=%s",
                        symbol, position_before.side.value, authorized_exit, pivot_reason,
                    )
                authorized_exit = None
        # 一般出場只由開倉後的 5m 真峰／真谷授權；帳戶硬止損與緊急避險仍獨立生效。

        if authorized_exit:
            intent = TradeIntent(
                intent_type=IntentType.CLOSE_ALL,
                symbol=symbol,
                side=position_before.side,
                price=quote,
                reason=authorized_exit,
            )
        elif intent.is_open:
            # State A: holding position -> ignore secondary/same-direction open signals (no pyramid).
            intent = TradeIntent(
                IntentType.NONE,
                symbol=symbol,
                reason="STATE_A_HOLD_NO_PYRAMID",
            )
        elif intent.is_close:
            reason_upper = str(intent.reason or "").upper()
            from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
            is_position_stop = any(token in reason_upper for token in ("HARD_STOP", "STOP_LOSS"))
            if is_position_stop and not POSITION_HARD_STOPS_ENABLED:
                logger.info(
                    "STEP4_POSITION_STOP_DISABLED symbol=%s side=%s reason=%s",
                    symbol, position_before.side.value, intent.reason,
                )
                intent = TradeIntent(IntentType.NONE, symbol=symbol)
            elif not any(token in reason_upper for token in (
                "CIRCUIT_BREAKER", "WATERFALL", "EMERGENCY",
            )):
                # Phase 1 & 5: 完全禁止 1M 小週期訊號直接或間接觸發一般平倉
                logger.info(
                    "🛡️ [ORDINARY_EXIT_1M_DISABLED] symbol=%s side=%s blocked_1m_reason=%s htf_status=%s",
                    symbol, position_before.side.value, intent.reason, htf_exit_reason,
                )
                intent = TradeIntent(IntentType.NONE, symbol=symbol)
    if same_bar_pivot_flip and intent.is_open:
        last_side = getattr(sm, "last_closed_side", None)
        if intent.side == last_side:
            logger.info(
                "STEP4_PIVOT_FLIP_REJECT_SAME_SIDE symbol=%s side=%s",
                symbol, intent.side.value if intent.side else "",
            )
            return
    if persist_enabled and position_before is sm.current_position and position_before is not None:
        extrema_after = (
            float(position_before.extra.get("highest_price", 0.0) or 0.0),
            float(position_before.extra.get("lowest_price", 0.0) or 0.0),
        )
        if extrema_after != extrema_before:
            sm.save()

    # Closed-candle signal, live-quote execution: recheck the selected KC room at
    # the actual submission price so a valid close cannot become a late chase.
    if intent.is_open:
        from core.services.entry_contract import entry_candle_color_problem
        _lobster_signal_for_color = (intent.extra or {}).get("lobster_5m_state_entry", {})
        _lobster_closed_entry_valid = False
        if (
            is_lobster_5m_state_entry
            and isinstance(_lobster_signal_for_color, dict)
            and _lobster_signal_for_color.get("valid") is True
            and _lobster_signal_for_color.get("side") == intent.side.value
        ):
            from core.services.lobster_5m_policy import evaluate_lobster_3m1m_entry
            _entry_attrs = getattr(frame, "attrs", {}) or {}
            _frame_3m = _entry_attrs.get("df_3m") if isinstance(_entry_attrs, dict) else None
            _frame_5m = _entry_attrs.get("df_5m") if isinstance(_entry_attrs, dict) else None
            _verified_side, _verified_reason, _verified_lobster = evaluate_lobster_3m1m_entry(
                frame, _frame_3m, float(quote),
                quote_timestamp=_entry_quote_timestamp,
                frame_5m=_frame_5m,
                last_entry_5m_bar_ms=getattr(sm, "last_lobster_5m_entry_bar_ms", 0),
                symbol=symbol,
            )
            _lobster_closed_entry_valid = bool(
                _verified_side == intent.side.value
                and _verified_lobster.get("signal_id") == _lobster_signal_for_color.get("signal_id")
            )
            if not _lobster_closed_entry_valid:
                audit_entry_block(
                    "LOBSTER_FINAL_3M1M_STATE_REVALIDATION",
                    str(_verified_reason or "BLOCKED_LOBSTER_SIGNAL_CHANGED"),
                    intent.side.value,
                    entry_details=_verified_lobster,
                )
                return
            _verified_lobster["valid"] = True
            intent.extra = dict(intent.extra or {})
            intent.extra["lobster_5m_state_entry"] = _verified_lobster
            intent.extra["lobster_3m1m_state_entry"] = _verified_lobster
            intent.extra["frame_3m"] = _frame_3m
            intent.extra["frame_5m"] = _frame_5m
            intent.extra["lobster_entry_5m_bar_open_ms"] = int(
                _verified_lobster.get("entry_5m_bar_open_ms") or 0
            )
            frame.attrs["lobster_5m_state_entry"] = _verified_lobster
        candle_color_problem = None if _lobster_closed_entry_valid else entry_candle_color_problem(
            frame, quote, intent.side.value if intent.side else "", symbol=symbol,
        )
        if candle_color_problem:
            log_entry_gate(
                engine, symbol, intent.side.value if intent.side else "NONE",
                "EXECUTION", candle_color_problem, current_bar_open_ms,
                quote=float(quote), live_bar_open=float(live_bar_open),
            )
            logger.warning(
                "ENTRY_CANDLE_COLOR_VETO symbol=%s side=%s reason=%s quote=%.8f live_open=%.8f",
                symbol, intent.side.value if intent.side else "NONE",
                candle_color_problem, float(quote), float(live_bar_open),
            )
            return

        # The strategy signal is based on a completed candle, but submission
        # happens at the live quote. Revalidate side, MA ordering, MA5 slope,
        # and the live candle color together so a stale SHORT cannot be sent
        # after momentum has turned bullish (or vice versa).
        from core.paper_account import PaperAccount
        if (
            isinstance(getattr(engine, "account", None), PaperAccount)
            and intent.side == Side.SHORT
            and not is_htf_only_entry
            and not is_lobster_5m_state_entry
        ):
            from core.services.paper_entry_guard import paper_short_entry_problem

            short_problem = paper_short_entry_problem(frame, quote, intent.reason)
            if short_problem:
                logger.warning(
                    "🛡️ [STEP4_PAPER_SHORT_ENTRY_VETO] symbol=%s reason=%s",
                    symbol, short_problem,
                )
                return

        is_pivot_flip_intent = intent.reason.startswith("TRUE_PIVOT_FLIP_")
        lobster_htf_reversal_bypass = _lobster_confirmed_opposite_htf_reversal(
            symbol, sm, frame, intent.side, current_bar_open_ms,
        )
        from core.services.ma5_entry_slope import quote_adjusted_entry_mas

        lobster_5m_active = is_lobster_mapped_turn_entry or lobster_5m_policy_enabled(symbol)
        live_mas = None if lobster_5m_active else quote_adjusted_entry_mas(frame, quote)
        if live_mas is None and not lobster_5m_active:
            ma_alignment_problem = "BLOCKED_LIVE_MA5_MA15_DATA_INVALID"
            log_entry_gate(
                engine, symbol, intent.side.value if intent.side else "NONE",
                "EXECUTION", ma_alignment_problem, current_bar_open_ms,
                quote=float(quote), live_bar_open=float(live_bar_open),
            )
            logger.warning(
                "ENTRY_MA_ALIGNMENT_VETO symbol=%s side=%s reason=%s",
                symbol, intent.side.value if intent.side else "NONE",
                ma_alignment_problem,
            )
            return
        live_ma5, previous_ma5, live_ma15 = live_mas or (0.0, 0.0, 0.0)
        if lobster_5m_active:
            ma_alignment_problem = None
        elif intent.side == Side.LONG and live_ma5 <= live_ma15:
            ma_alignment_problem = "BLOCKED_LONG_MA5_NOT_ABOVE_MA15"
        elif intent.side == Side.SHORT and live_ma5 >= live_ma15:
            ma_alignment_problem = "BLOCKED_SHORT_MA5_NOT_BELOW_MA15"
        else:
            ma_alignment_problem = None
        if ma_alignment_problem:
            log_entry_gate(
                engine, symbol, intent.side.value if intent.side else "NONE",
                "EXECUTION", ma_alignment_problem, current_bar_open_ms,
                quote=float(quote), live_bar_open=float(live_bar_open),
                live_ma5=float(live_ma5), live_ma15=float(live_ma15),
            )
            logger.warning(
                "ENTRY_MA_ALIGNMENT_VETO symbol=%s side=%s reason=%s ma5=%.8f ma15=%.8f",
                symbol, intent.side.value if intent.side else "NONE",
                ma_alignment_problem, live_ma5, live_ma15,
            )
            return
        if lobster_5m_active:
            direction_valid = True
        elif paper_core_three_line_entry:
            # The HTF signal may authorize a setup, but cannot override the
            # live 1m candle direction or MA5/MA15 ordering.
            direction_valid = (
                quote > live_bar_open
                if intent.side == Side.LONG
                else quote < live_bar_open
            )
        else:
            if intent.side == Side.LONG:
                direction_valid = (
                    quote > live_bar_open
                    and live_ma5 > previous_ma5
                )
            else:
                direction_valid = (
                    quote < live_bar_open
                    and live_ma5 < previous_ma5
                )
        if not direction_valid:
            logger.warning(
                "🛡️ [STEP4_DRY_RUN_DIRECTION_VETO] symbol=%s side=%s quote=%.8f live_open=%.8f ma5=%.8f ma15=%.8f prev_ma5=%.8f reason=LIVE_SIDE_MISMATCH",
                symbol, intent.side.value if intent.side else "", quote,
                live_bar_open,
                live_ma5, live_ma15, previous_ma5,
            )
            return

        is_non_chop_cross = intent.reason in (
            "非盤整黃金交叉+實體綠K",
            "非盤整死亡交叉+實體紅K",
        ) or is_pivot_flip_intent
        kc_mid = float(intent.indicators.get("kc_mid", curr_row.get("kc_middle", 0.0)))
        kc_upper = float(intent.indicators.get("kc_upper_out", curr_row.get("kc_upper", 0.0)))
        kc_lower = float(intent.indicators.get("kc_lower_out", curr_row.get("kc_lower", 0.0)))
        min_room_ratio = float(intent.indicators.get(
            "min_kc_room_ratio_long" if intent.side == Side.LONG else "min_kc_room_ratio_short",
            0.25,
        ))
        half_width = kc_upper - kc_mid
        if is_lobster_5m_state_entry:
            quote_valid = math.isfinite(float(quote)) and float(quote) > 0
            room_ratio = -1.0
        elif is_lobster_mapped_turn_entry:
            quote_valid = math.isfinite(float(quote)) and float(quote) > 0
            room_ratio = -1.0
        elif paper_core_three_line_entry:
            quote_valid = math.isfinite(float(quote)) and float(quote) > 0
            room_ratio = -1.0
        elif is_non_chop_cross:
            live_color_ok = (
                quote > live_bar_open and quote > inp.ma5
                if intent.side == Side.LONG
                else quote < live_bar_open and quote < inp.ma5
            )
            quote_valid = live_color_ok
            room_ratio = -1.0
        elif intent.side == Side.LONG:
            room_ratio = (
                (kc_upper - quote) / half_width
                if half_width > 0 else -1.0
            )
            quote_valid = quote > kc_mid and room_ratio >= min_room_ratio
        else:
            half_width = kc_mid - kc_lower
            room_ratio = (
                (quote - kc_lower) / half_width
                if half_width > 0 else -1.0
            )
            quote_valid = quote < kc_mid and room_ratio >= min_room_ratio
        if not quote_valid:
            logger.info(
                "🛡️ [STEP4_DRY_RUN_ENTRY_REJECTED] symbol=%s side=%s quote=%.8f kc_room=%.3f reason=LIVE_QUOTE_CHASE",
                symbol, intent.side.value if intent.side else "", quote, room_ratio,
            )
            return
        intent.price = quote
    elif intent.is_close:
        # Record and settle at the executable quote, while the exit signal
        # itself remains based on the last completed candle.
        intent.price = quote

    # 4b. 週期性結構化觀測日誌 (每 15 秒輸出一次即時策略狀態)
    now_ts = time.time()
    last_log_ts = getattr(sm, "_last_eval_log_ts", 0.0)
    if (now_ts - last_log_ts) >= 15.0:
        sm._last_eval_log_ts = now_ts
        intent_reason = str(getattr(intent, "reason", "") or "")
        logger.info(
            "🔭 [STEP4_DRY_RUN_EVAL] symbol=%s quote=%.6f ema20=%.6f atr=%.6f ma5=%.6f ma15=%.6f oi_chg=%.2f%% fr=%.4f%% bal=%.2f notional=%.2f intent=%s reason=%s status=%s",
            symbol, inp.close, inp.ema20, inp.atr, inp.ma5, inp.ma15, inp.oi_change_pct, inp.funding_rate * 100,
            paper_tracker.current_balance, dynamic_notional, intent.intent_type.value, intent_reason, sm.status.value,
        )
        # 3. 開倉條件診斷日誌 (大週期狀態 / 小週期觸發 / 風控倉位檢查)
        try:
            from core.gates.htf_trend_lock import has_htf_trend_data, validate_htf_entry_trend
            from core.services.exits.black_swan_protection import is_black_swan_cooldown_active
            diag_side = (
                intent.side.value if getattr(intent, "side", None)
                else ("LONG" if htf_dir == "UPTREND" else ("SHORT" if htf_dir == "DOWNTREND" else "LONG"))
            )
            if has_htf_trend_data(frame):
                diag_htf_ok, diag_htf_reason, _ = validate_htf_entry_trend(
                    frame, diag_side, symbol=symbol,
                )
            else:
                diag_htf_ok, diag_htf_reason = False, "HTF_DATA_UNAVAILABLE"
            diag_ltf_side = paper_core_signal.get("target_side") if isinstance(paper_core_signal, dict) else None
            diag_ltf_ok = diag_ltf_side in ("LONG", "SHORT")
            diag_ltf_reason = (
                paper_core_signal.get("reason")
                if isinstance(paper_core_signal, dict)
                else intent_reason
            )
            diag_bs_frozen, diag_bs_rem = is_black_swan_cooldown_active(
                sm, getattr(engine, "account", None), symbol,
            )
            diag_risk_reasons = []
            if sm.status != PositionStatus.NONE or position_before is not None:
                diag_risk_reasons.append(f"IN_POSITION({sm.status.value})")
            if diag_bs_frozen:
                diag_risk_reasons.append(f"BS_COOLDOWN({diag_bs_rem:.0f}s)")
            if getattr(sm, "wave_trade_count", 0) >= 2:
                diag_risk_reasons.append(f"WAVE_MAX({sm.wave_trade_count}/2)")
            if getattr(sm, "last_exit_reason", "") == "STOP_LOSS":
                diag_risk_reasons.append("LAST_EXIT_SL_LOCK")
            diag_risk_ok = len(diag_risk_reasons) == 0
            logger.info(
                "🔬 [ENTRY_DIAG] symbol=%s htf_ok=%s(dir=%s,reason=%s) ltf_ok=%s(side=%s,reason=%s) risk_pos_ok=%s(status=%s,wave=%d/2,last_exit=%s,reason=%s)",
                symbol,
                diag_htf_ok, htf_dir, diag_htf_reason,
                diag_ltf_ok, diag_ltf_side, diag_ltf_reason,
                diag_risk_ok, sm.status.value, int(getattr(sm, "wave_trade_count", 0) or 0),
                getattr(sm, "last_exit_reason", "") or "NONE",
                ",".join(diag_risk_reasons) if diag_risk_reasons else "OK",
            )
        except Exception as diag_err:
            logger.debug("ENTRY_DIAG_ERROR symbol=%s err=%s", symbol, diag_err)
        if "decision_json" in intent.indicators:
            logger.info("📊 [DECISION_JSON] %s", json.dumps(intent.indicators["decision_json"], ensure_ascii=False))

    # 5. 透過網關乾跑執行並同步狀態機
    if intent.intent_type != IntentType.NONE:
        if intent.is_open:
            if current_bar_open_ms is None:
                logger.error(
                    "STEP4_ENTRY_BLOCKED_NO_CANDLE_ID symbol=%s side=%s",
                    symbol, intent.side.value if intent.side else "",
                )
                return
            # ── [SAFETY_LOCK_CHECK] MANUAL_REVIEW / RECONCILIATION_REQUIRED 嚴禁開倉 ──
            _acct_obj = getattr(engine, "account", None)
            _cas_snapshot = exec_store.get_cas_state(symbol) if exec_store is not None else {}
            if (
                bool(getattr(sm, "manual_review", False))
                or bool(getattr(sm, "reconciliation_required", False))
                or bool(getattr(_acct_obj, "manual_review", False))
                or bool(getattr(_acct_obj, "reconciliation_required", False))
                or bool(_cas_snapshot.get("manual_review"))
                or bool(_cas_snapshot.get("reconciliation_required"))
            ):
                logger.warning(
                    "🛑 [STEP4_SAFETY_LOCK_BLOCKED] symbol=%s side=%s — MANUAL_REVIEW/RECONCILIATION_REQUIRED 啟用中，禁止新開倉",
                    symbol, intent.side.value if intent.side else "",
                )
                audit_entry_block(
                    "ENTRY_SAFETY_LOCK",
                    "MANUAL_REVIEW_OR_RECONCILIATION_REQUIRED",
                    intent.side.value if intent.side else "NONE",
                )
                return
            from core.symbol_aliases import to_canonical_display_symbol
            from core.paper_account import PaperAccount
            from core.services.exits.black_swan_protection import is_black_swan_cooldown_active

            bs_frozen, bs_rem = is_black_swan_cooldown_active(
                sm, getattr(engine, "account", None), symbol,
            )
            if bs_frozen:
                logger.info(
                    "🧊 [BLACK_SWAN_COOLDOWN] symbol=%s side=%s remaining=%.0fs — 黑天鵝熔斷冷卻期內禁止任何新開倉",
                    symbol, intent.side.value if intent.side else "", bs_rem,
                )
                audit_entry_block(
                    "BLACK_SWAN_COOLDOWN",
                    f"BLACK_SWAN_COOLDOWN_ACTIVE_{bs_rem:.0f}s",
                    intent.side.value if intent.side else "NONE",
                )
                return

            # Every automatic Paper entry must pass the shared closed-candle
            # consolidation check, including HTF-only and pivot-flip entries.
            if (
                isinstance(getattr(engine, "account", None), PaperAccount)
                and not is_lobster_5m_state_entry
            ):
                from core.services.paper_entry_guard import paper_entry_precondition

                chop_allowed, chop_reason = paper_entry_precondition(frame)
                if not chop_allowed:
                    logger.info(
                        "🛡️ [STEP4_PAPER_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                        symbol, intent.side.value if intent.side else "", chop_reason,
                    )
                    audit_entry_block(
                        "PAPER_ENTRY_CHOP",
                        str(chop_reason),
                        intent.side.value if intent.side else "NONE",
                    )
                    return

            post_exit_same_side_authorized = False
            # Candidate only: the closed-bar gate below remains authoritative.
            _last_side_raw = getattr(sm, "last_closed_side", None)
            _last_side_text = str(getattr(_last_side_raw, "value", _last_side_raw) or "").upper()
            _last_reason_text = str(getattr(sm, "last_closed_reason", "") or "").upper()
            _flip_age_ms = now_ms - int(getattr(sm, "last_closed_timestamp_ms", 0) or 0)
            post_exit_fast_flip_candidate = (
                _last_side_text in {"LONG", "SHORT"} and intent.side is not None
                and _last_side_text != intent.side.value and 0 <= _flip_age_ms <= 600_000
                and any(k in _last_reason_text for k in (
                    "EXIT_BY_HTF_5M_MIDLINE_REVERSAL", "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
                    "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
                    "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
                    "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
                    "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
                    "EXIT_BY_HTF_CYCLE_END", "NORMAL_TREND_REVERSAL", "TREND_REVERSAL",
                )) and not any(k in _last_reason_text for k in (
                    "WATERFALL", "CIRCUIT", "HARD_STOP", "STOP_LOSS",
                    "LIQUIDATION", "ABNORMAL", "SPIKE", "EXTREME",
                ))
            )
            if not is_pivot_flip_intent and not is_lobster_5m_state_entry:
                if isinstance(getattr(engine, "account", None), PaperAccount) and not is_htf_only_entry and not post_exit_fast_flip_candidate:
                    from core.services.paper_dual_trend_policy import paper_entry_problem
                    trend_problem = paper_entry_problem(
                        frame,
                        intent.side,
                        quote=quote,
                        account=getattr(engine, "account", None),
                        htf_trend=curr_macro_trend,
                        last_closed_side=getattr(sm, "last_closed_side", None),
                        last_closed_timestamp_ms=getattr(sm, "last_closed_timestamp_ms", None),
                    )
                    if trend_problem:
                        logger.info(
                            "🛡️ [STEP4_PAPER_TREND_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                            symbol, intent.side.value if intent.side else "", trend_problem,
                        )
                        audit_entry_block(
                            "PAPER_HTF_TREND",
                            str(trend_problem),
                            intent.side.value if intent.side else "NONE",
                        )
                        return
                # ── [POST_EXIT_5M_REENTRY_GUARD] 新 1M 訊號須通過 5M/15M 結構驗證，舊訊號失效 ──
                try:
                    from core.services.post_exit_reentry_guard import evaluate_post_exit_5m_reentry_gate
                    _attrs_pe = getattr(frame, "attrs", {}) or {}
                    _sig_bar_ms = (
                        (getattr(intent, "extra", None) or {}).get("closed_bar_timestamp")
                        or signal_bar_ms
                    )
                    _signal_after_exit = False
                    try:
                        _sig_ms = int(float(_sig_bar_ms)) if _sig_bar_ms is not None else 0
                        _exit_ms = int(getattr(sm, "last_exit_candle_ts", 0) or 0)
                        if 0 < _sig_ms < 1_000_000_000_000:
                            _sig_ms *= 1000
                        if 0 < _exit_ms < 1_000_000_000_000:
                            _exit_ms *= 1000
                        _signal_after_exit = _sig_ms > 0 and _exit_ms > 0 and _sig_ms > _exit_ms
                    except (TypeError, ValueError, OverflowError):
                        _signal_after_exit = False
                    _last_closed_side_for_reentry = getattr(sm, "last_closed_side", None)
                    _last_closed_side_for_reentry = getattr(
                        _last_closed_side_for_reentry, "value", _last_closed_side_for_reentry,
                    )
                    _mapped_turn_is_opposite_reversal = (
                        is_lobster_mapped_turn_entry
                        and intent.side is not None
                        and str(_last_closed_side_for_reentry or "").upper() in {"LONG", "SHORT"}
                        and str(_last_closed_side_for_reentry or "").upper()
                        != intent.side.value
                    )
                    if _mapped_turn_is_opposite_reversal and _signal_after_exit:
                        logger.info(
                            "LOBSTER_POST_EXIT_WAIT_BYPASSED symbol=%s side=%s reason=FRESH_MAPPED_5M_TURN",
                            symbol, intent.side.value if intent.side else "",
                        )
                        _pe_ok, _pe_reason, _pe_det = True, "FRESH_LOBSTER_MAPPED_5M_TURN", {}
                    elif lobster_htf_reversal_bypass and _signal_after_exit:
                        logger.info(
                            "LOBSTER_POST_EXIT_5M_WAIT_BYPASSED symbol=%s side=%s reason=FRESH_1M_SIGNAL_AND_CONFIRMED_OPPOSITE_HTF",
                            symbol, intent.side.value if intent.side else "",
                        )
                        _pe_ok, _pe_reason, _pe_det = True, "CONFIRMED_OPPOSITE_HTF_REVERSAL", {}
                    else:
                        _pe_ok, _pe_reason, _pe_det = evaluate_post_exit_5m_reentry_gate(
                            state_machine=sm,
                            target_side=intent.side.value if intent.side else "",
                            symbol=symbol,
                            quote=quote,
                            frame_1m=frame,
                            frame_5m=_attrs_pe.get("df_5m"),
                            frame_15m=_attrs_pe.get("df_15m"),
                            current_1m_bar_ms=current_bar_open_ms,
                            signal_bar_ms=_sig_bar_ms,
                        )
                    if not _pe_ok:
                        audit_entry_block(
                            "POST_EXIT_REENTRY",
                            str(_pe_reason),
                            intent.side.value if intent.side else "NONE",
                            gate_details=_pe_det,
                        )
                        logger.info(
                            "🛡️ [POST_EXIT_5M_REENTRY_BLOCKED] symbol=%s side=%s reason=%s det=%s",
                            symbol, intent.side.value if intent.side else "", _pe_reason, _pe_det,
                        )
                        return
                    post_exit_same_side_authorized = (
                        _pe_ok
                        and _pe_reason in {
                            "PERMIT_POST_EXIT_SAME_SIDE_REENTRY",
                            "FRESH_LOBSTER_MAPPED_5M_TURN",
                        }
                        and intent.side.value == str(
                            getattr(getattr(sm, "last_closed_side", None), "value",
                                    getattr(sm, "last_closed_side", None)) or ""
                        ).upper()
                    )
                    post_exit_fast_flip_candidate = _pe_ok and _pe_reason in {
                        "PERMIT_POST_EXIT_FAST_FLIP",
                        "PERMIT_POST_EXIT_5M_SHORT_TO_LONG",
                        "PERMIT_LOBSTER_5M_REVERSAL_FLIP",
                    }
                except Exception as _pe_err:
                    audit_entry_block(
                        "POST_EXIT_REENTRY",
                        f"POST_EXIT_REENTRY_EVALUATION_ERROR:{type(_pe_err).__name__}",
                        intent.side.value if intent.side else "NONE",
                    )
                    logger.exception("POST_EXIT_5M_REENTRY_ERR symbol=%s", symbol)
                    return
                from core.gates.htf_trend_lock import has_htf_trend_data, validate_htf_entry_trend
                if (has_htf_trend_data(frame) and not post_exit_same_side_authorized
                        and not post_exit_fast_flip_candidate
                        and not is_lobster_mapped_turn_entry):
                    # ── [HTF_CYCLE_START 優先窗口] 大週期剛啟動的前3根K線優先放行（若乖離不過大）──
                    _cycle_start_bypass = False
                    try:
                        from core.gates.htf_trend_lock import htf_cycle_start_evidence
                        attrs_htf_e = getattr(frame, "attrs", {}) or {}
                        _cs_ev = htf_cycle_start_evidence(
                            frame, intent.side.value,
                            frame_5m=attrs_htf_e.get("df_5m"),
                            frame_15m=attrs_htf_e.get("df_15m"),
                        )
                        if _cs_ev:
                            # 乖離過濾：距 KC 中軌超過 1.5 ATR 禁止追單
                            _cs_kc_mid = float((frame.iloc[-1] if len(frame) >= 1 else {}).get("kc_middle", 0) or 0)
                            _cs_atr = float((frame.iloc[-1] if len(frame) >= 1 else {}).get("atr", 0) or 0)
                            _cs_bias = abs(float(quote) - _cs_kc_mid) / max(_cs_atr, 1e-9) if _cs_atr > 0 else 999
                            if _cs_bias <= 1.5:
                                _cycle_start_bypass = True
                                logger.info(
                                    "🟢 [HTF_CYCLE_START_PRIORITY] symbol=%s side=%s bias_atr=%.2f ev=%s — 大週期剛啟動，優先放行開倉",
                                    symbol, intent.side.value, _cs_bias, _cs_ev,
                                )
                            else:
                                logger.info(
                                    "🔶 [HTF_CYCLE_START_BIAS_BLOCK] symbol=%s side=%s bias_atr=%.2f > 1.5 — 乖離過大，禁止追單",
                                    symbol, intent.side.value, _cs_bias,
                                )
                    except Exception as _cs_err:
                        logger.debug("HTF_CYCLE_START_ERR symbol=%s err=%s", symbol, _cs_err)

                    if not _cycle_start_bypass:
                        htf_ok, htf_reason, _ = validate_htf_entry_trend(
                            frame, intent.side.value, symbol=symbol,
                        )
                        if not htf_ok:
                            audit_entry_block(
                                "HTF_TREND_LOCK",
                                str(htf_reason),
                                intent.side.value if intent.side else "NONE",
                            )
                            logger.info(
                                "🛡️ [STEP4_HTF_STATE_D_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                                symbol, intent.side.value if intent.side else "", htf_reason,
                            )
                            return

            # 4a. 4道鐵律審查（波段上限鎖、PROFIT_LOCK 順勢 Re-Entry 上限 2 次、平倉冷卻鎖、單根K線唯一開倉鎖）
            closed_row = frame.iloc[-2] if len(frame) >= 2 else curr_row
            unclosed_live_row = frame.iloc[-1]
            c_open = float(closed_row.get("open", 0.0))
            c_close = float(closed_row.get("close", 0.0))
            c_ma5 = float(closed_row.get("ma5", 0.0))
            c_kc_mid = float(closed_row.get("kc_middle", 0.0))
            c_ma15 = float(closed_row.get("ma15", 0.0))

            last_closed_side = getattr(sm, "last_closed_side", None)
            last_closed_side = getattr(last_closed_side, "value", last_closed_side)
            last_closed_reason_str = str(getattr(sm, "last_closed_reason", "") or "")
            last_closed_bar_open_ms = (int(last_closed_ts // 60_000) * 60_000) if last_closed_ts > 0 else 0
            passed_at_least_one_bar = (
                last_closed_bar_open_ms <= 0
                or current_bar_open_ms > last_closed_bar_open_ms
            )
            lobster_mapped_turn_reversal = bool(
                is_lobster_mapped_turn_entry
                and last_closed_side in ("LONG", "SHORT")
                and last_closed_side != intent.side.value
                and passed_at_least_one_bar
                and not any(token in last_closed_reason_str.upper() for token in (
                    "WATERFALL", "CIRCUIT", "HARD_STOP", "STOP_LOSS",
                    "LIQUIDATION", "ABNORMAL", "SPIKE", "EXTREME",
                    "BREACH", "EMERGENCY", "ENTRY_ENGULF_MIDLINE_STOP",
                ))
            )

            # PROFIT_LOCK 與同波段順勢 Re-Entry 檢查（MAX_REENTRY_PER_WAVE = 2，同根禁止接回）
            is_last_profit_lock = bool(hasattr(sm, "_is_last_closed_profit_lock") and sm._is_last_closed_profit_lock())
            is_profit_lock_reentry = (
                is_last_profit_lock
                and last_closed_side == intent.side.value
                and not is_lobster_5m_state_entry
            )
            is_same_wave_reentry = (
                last_closed_side in ("LONG", "SHORT")
                and last_closed_side == intent.side.value
                and not is_pivot_flip_intent
                and not is_lobster_5m_state_entry
            )
            if is_profit_lock_reentry or is_same_wave_reentry:
                if not passed_at_least_one_bar:
                    logger.info(
                        "🛡️ [REENTRY_SAME_BAR_BLOCKED] symbol=%s side=%s 平倉後同根 K 線禁止接回",
                        symbol, intent.side.value,
                    )
                    audit_entry_block(
                        "POST_EXIT_REENTRY",
                        "BLOCKED_SAME_1M_BAR_POST_EXIT",
                        intent.side.value,
                    )
                    return
                reentry_cnt = int(getattr(sm, "re_entry_count_in_wave", 0) or 0)
                if reentry_cnt >= 2:
                    logger.info(
                        "🛡️ [BLOCKED_MAX_REENTRY_PER_WAVE] symbol=%s side=%s count=%d/2 — 已達波段順勢接回上限",
                        symbol, intent.side.value, reentry_cnt,
                    )
                    audit_entry_block(
                        "REENTRY_LIMIT",
                        f"BLOCKED_MAX_REENTRY_PER_WAVE_{reentry_cnt}",
                        intent.side.value,
                    )
                    return
                if is_profit_lock_reentry and not str(intent.reason or "").startswith("REENTRY_"):
                    intent.reason = f"REENTRY_{intent.side.value}:{intent.reason}"

            # 鐵律 1: 波段次數上限鎖 (一般開倉最多 2 次；PROFIT_LOCK Re-Entry 改由 re_entry_count_in_wave <= 2 管制；FLIP 反手不阻擋)
            if getattr(sm, "wave_trade_count", 0) >= 2 and not (
                is_profit_lock_reentry or is_pivot_flip_intent
                or lobster_htf_reversal_bypass or lobster_mapped_turn_reversal
                or post_exit_fast_flip_candidate or is_lobster_5m_state_entry
            ):
                logger.info("🛡️ [LOCK] symbol=%s 本波段已滿2單 (count=%d)，等待大週期轉向", symbol, sm.wave_trade_count)
                audit_entry_block(
                    "WAVE_TRADE_LIMIT",
                    f"BLOCKED_WAVE_TRADE_LIMIT_{sm.wave_trade_count}",
                    intent.side.value if intent.side else "NONE",
                )
                return

            # 鐵律 2: 上一筆止損平倉後進入有限冷卻與 HTF 確認解鎖機制（Phase 4）
            if getattr(sm, "last_exit_reason", "") == "STOP_LOSS" and not (
                lobster_htf_reversal_bypass or lobster_mapped_turn_reversal
                or is_lobster_5m_state_entry
            ):
                from core.services.exits.htf_only_exit import evaluate_sl_lock_unlock
                sl_unlocked, sl_unlock_reason = evaluate_sl_lock_unlock(
                    sm, frame, now_ms=now_ms, persist=persist_enabled,
                )
                if not sl_unlocked:
                    logger.info(
                        "🛡️ [LAST_EXIT_SL_LOCK] symbol=%s reason=%s — 鎖定中禁止開倉",
                        symbol, sl_unlock_reason,
                    )
                    audit_entry_block(
                        "STOP_LOSS_REENTRY_LOCK",
                        str(sl_unlock_reason),
                        intent.side.value if intent.side else "NONE",
                    )
                    return
            elif (lobster_htf_reversal_bypass or lobster_mapped_turn_reversal) and getattr(sm, "last_exit_reason", "") == "STOP_LOSS":
                sm.last_exit_reason = ""
                if persist_enabled:
                    sm.save()
                logger.info(
                    "LOBSTER_SL_LOCK_RELEASED_BY_CONFIRMED_HTF_REVERSAL symbol=%s from=%s to=%s",
                    symbol, getattr(sm, "last_closed_side", ""), intent.side.value,
                )

            is_reversal_exit_reason = (
                last_closed_reason_str == "EXIT_BY_HTF_CYCLE_END"
                or last_closed_reason_str in {
                    "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
                    "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
                    "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
                    "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
                    "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
                    "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
                }
                or "TRUE_PIVOT_MIDLINE_REVERSAL" in last_closed_reason_str
            )
            is_new_core_cycle_after_exit = (
                paper_core_three_line_entry
                and (
                    (is_reversal_exit_reason and last_closed_side != intent.side.value)
                    or is_profit_lock_reentry
                    or lobster_htf_reversal_bypass
                    or lobster_mapped_turn_reversal
                )
                and passed_at_least_one_bar
            )

            # 鐵律 2b: 若上一筆是見好就收 (TAKE_PROFIT)，必須「真回踩」才准二次接回
            if (
                getattr(sm, "last_exit_reason", "") == "TAKE_PROFIT"
                and getattr(sm, "last_exit_price", 0.0) > 0
                and not paper_core_three_line_entry
                and not post_exit_same_side_authorized
                and not is_lobster_5m_state_entry
            ):
                last_ep = sm.last_exit_price
                if intent.side == Side.LONG:
                    # 做多接回：價格必須先實質回調（低於 last_exit_price 至少 0.4% 且靠近中軌或 MA15），上一根已收盤K線翻紅站回 MA5
                    pullback_dist_ok = (last_ep - quote) / last_ep >= 0.004
                    near_support_ok = (quote <= max(c_kc_mid, c_ma15) * 1.003)
                    closed_bar_confirmed = (c_close > c_open) and (c_close > c_ma5)
                    if not (pullback_dist_ok and near_support_ok and closed_bar_confirmed):
                        logger.info(
                            "🛡️ [WAIT_PULLBACK] symbol=%s 見好就收後等待回踩中軌，禁止原位追單 (dist_ok=%s near_mid=%s bar_green=%s)",
                            symbol, pullback_dist_ok, near_support_ok, closed_bar_confirmed,
                        )
                        audit_entry_block(
                            "POST_EXIT_PULLBACK",
                            "TAKE_PROFIT_REENTRY_PULLBACK_NOT_CONFIRMED",
                            intent.side.value,
                            gate_details={
                                "pullback_dist_ok": pullback_dist_ok,
                                "near_support_ok": near_support_ok,
                                "closed_bar_confirmed": closed_bar_confirmed,
                            },
                        )
                        return
                elif intent.side == Side.SHORT:
                    # 做空接回：價格必須先實質反彈（高於 last_exit_price 至少 0.4% 且靠近中軌或 MA15），上一根已收盤K線翻黑跌破 MA5
                    bounce_dist_ok = (quote - last_ep) / last_ep >= 0.004
                    near_res_ok = (quote >= min(c_kc_mid, c_ma15) * 0.997)
                    closed_bar_confirmed = (c_close < c_open) and (c_close < c_ma5)
                    if not (bounce_dist_ok and near_res_ok and closed_bar_confirmed):
                        logger.info(
                            "🛡️ [WAIT_PULLBACK] symbol=%s 見好就收後等待回踩中軌，禁止原位追單 (dist_ok=%s near_mid=%s bar_red=%s)",
                            symbol, bounce_dist_ok, near_res_ok, closed_bar_confirmed,
                        )
                        audit_entry_block(
                            "POST_EXIT_PULLBACK",
                            "TAKE_PROFIT_REENTRY_PULLBACK_NOT_CONFIRMED",
                            intent.side.value,
                            gate_details={
                                "bounce_dist_ok": bounce_dist_ok,
                                "near_res_ok": near_res_ok,
                                "closed_bar_confirmed": closed_bar_confirmed,
                            },
                        )
                        return

            # 鐵律 4: 防盤中未收盤 K 線逆勢大陰/大陽線 (以已收盤 df.iloc[-2] 為基準，未收盤大逆向一票否決)
            unclosed_open = float(unclosed_live_row.get("open", quote))
            live_atr = float(closed_row.get("atr", 0.0))
            if live_atr > 0 and not is_lobster_5m_state_entry:
                if intent.side == Side.LONG and (unclosed_open - quote) >= 0.6 * live_atr and quote < unclosed_open:
                    logger.info("🛡️ [VETO] symbol=%s 當前盤中出現逆勢大陰線，一票否決開多", symbol)
                    audit_entry_block(
                        "LIVE_CANDLE_COLOR",
                        "LIVE_ADVERSE_CANDLE_VETO",
                        intent.side.value,
                    )
                    return
                elif intent.side == Side.SHORT and (quote - unclosed_open) >= 0.6 * live_atr and quote > unclosed_open:
                    logger.info("🛡️ [VETO] symbol=%s 當前盤中出現逆勢大陽線，一票否決開空", symbol)
                    audit_entry_block(
                        "LIVE_CANDLE_COLOR",
                        "LIVE_ADVERSE_CANDLE_VETO",
                        intent.side.value,
                    )
                    return

            canonical_symbol = to_canonical_display_symbol(symbol)
            if (
                is_lobster_5m_state_entry
                and getattr(sm, "last_closed_side", None) is not None
            ):
                from core.services.post_exit_reentry_guard import (
                    lobster_post_exit_reentry_problem,
                )
                lobster_signal = (intent.extra or {}).get(
                    "lobster_3m1m_state_entry",
                ) or (intent.extra or {}).get("lobster_5m_state_entry", {})
                reentry_problem = lobster_post_exit_reentry_problem(
                    sm,
                    frame,
                    signal_bar_ms=(lobster_signal or {}).get("candle_bar_id"),
                    now_ms=_entry_quote_timestamp,
                    target_side=intent.side.value if intent.side else None,
                )
                if reentry_problem:
                    logger.info(
                        "LOBSTER_POST_EXIT_REENTRY_BLOCKED symbol=%s side=%s reason=%s",
                        symbol, intent.side.value if intent.side else "", reentry_problem,
                    )
                    audit_entry_block(
                        "POST_EXIT_REENTRY",
                        reentry_problem,
                        intent.side.value if intent.side else "NONE",
                    )
                    return
                last_exit_reason = str(
                    getattr(sm, "last_closed_reason", "") or "",
                ).upper()
                lobster_normal_exit = any(token in last_exit_reason for token in (
                    "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
                    "EXIT_BY_LOBSTER_5M_EMA7_1M_KC_MIDLINE_REVERSAL",
                    "EXIT_BY_LOBSTER_3M1M_EMA10_MIDLINE_REVERSAL",
                    "EXIT_BY_LOBSTER_1M_KC_MIDLINE_REVERSAL",
                    "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
                    "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
                    "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
                    "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
                ))
                same_side_long_reentry = (
                    intent.side == Side.LONG and last_closed_side == "LONG"
                )
                if (
                    lobster_normal_exit
                    and not same_side_long_reentry
                    and sm.status != PositionStatus.CIRCUIT_BREAKER
                ):
                    lobster_post_exit_reversal_ready = True
                    sm.cooldown_remaining_bars = 0
                    if sm.status == PositionStatus.COOLDOWN:
                        sm.status = PositionStatus.NONE
            # A level-triggered 5m state may bypass ordinary lifecycle cooldown,
            # but never an active circuit breaker.
            if sm.cooldown_remaining_bars > 0 and not (
                same_bar_pivot_flip
                and intent.side != getattr(sm, "last_closed_side", None)
            ) and not (lobster_htf_reversal_bypass or lobster_mapped_turn_reversal or post_exit_fast_flip_candidate) and not post_exit_same_side_authorized:
                logger.info(
                    "⏳ [STATE_COOLDOWN_ACTIVE (Remaining: %d K-lines)] symbol=%s side=%s — 平倉後降溫冷卻中，拒絕開倉",
                    sm.cooldown_remaining_bars, symbol,
                    intent.side.value if intent.side else "",
                )
                audit_entry_block(
                    "ENTRY_COOLDOWN",
                    f"STATE_COOLDOWN_ACTIVE_{sm.cooldown_remaining_bars}",
                    intent.side.value if intent.side else "NONE",
                )
                return
            if post_exit_fast_flip_candidate:
                sm.cooldown_remaining_bars = 0
                sm.status = PositionStatus.NONE
                allowed, block_reason = True, "AUTHORIZED_POST_EXIT_FAST_FLIP"
            elif same_bar_pivot_flip and intent.side != getattr(sm, "last_closed_side", None):
                sm.cooldown_remaining_bars = 0
                sm.status = PositionStatus.NONE
                allowed, block_reason = True, "AUTHORIZED_TRUE_PIVOT_OPPOSITE_FLIP"
            elif lobster_htf_reversal_bypass or lobster_mapped_turn_reversal:
                sm.cooldown_remaining_bars = 0
                sm.status = PositionStatus.NONE
                allowed, block_reason = True, "AUTHORIZED_LOBSTER_CONFIRMED_HTF_REVERSAL"
            elif post_exit_same_side_authorized:
                sm.cooldown_remaining_bars = 0
                sm.status = PositionStatus.NONE
                allowed, block_reason = True, "AUTHORIZED_POST_EXIT_SAME_SIDE_HTF_REENTRY"
            elif lobster_post_exit_reversal_ready:
                allowed, block_reason = True, "AUTHORIZED_LOBSTER_POST_EXIT_1M_COOLDOWN"
            else:
                allowed, block_reason = sm.can_open(intent.side)
            if not allowed:
                logger.info(
                    "🛡️ [STEP4_DRY_RUN_BLOCKED] symbol=%s side=%s reason=%s block=%s",
                    symbol, intent.side.value if intent.side else "", intent.reason, block_reason,
                )
                audit_entry_block(
                    "POSITION_STATE",
                    str(block_reason),
                    intent.side.value if intent.side else "NONE",
                )
                return

            current_pos_amt = (
                float(sm.current_position.qty)
                if sm.current_position and sm.current_position.is_active
                else 0.0
            )
            was_waterfall = bool(
                getattr(sm, "_last_exit_was_waterfall", False)
                and current_bar_open_ms != getattr(sm, "_waterfall_bar_ms", None)
            )
            guard_ok, guard_reason = exec_guard.can_open(
                intent.side.value if intent.side else "",
                current_pos_amt,
                allow_opposite_waterfall_reversal=was_waterfall,
                allow_opposite_confirmed_reversal=(
                    lobster_htf_reversal_bypass or lobster_mapped_turn_reversal
                    or post_exit_fast_flip_candidate or same_bar_pivot_flip
                    or is_lobster_5m_state_entry
                ),
            )
            if guard_ok and was_waterfall:
                sm._last_exit_was_waterfall = False
            if not guard_ok:
                logger.info(
                    "🛡️ [STEP4_EXEC_GUARD_OPEN_BLOCKED] symbol=%s side=%s reason=%s",
                    symbol, intent.side.value if intent.side else "", guard_reason,
                )
                audit_entry_block(
                    "EXECUTION_GUARD",
                    str(guard_reason),
                    intent.side.value if intent.side else "NONE",
                )
                return

            from contextlib import AsyncExitStack
            from core.paper_account import PaperAccount

            async with AsyncExitStack() as entry_stack:
                step4_entry_locks = getattr(engine, "_step4_entry_locks", None)
                if not isinstance(step4_entry_locks, dict):
                    step4_entry_locks = engine._step4_entry_locks = {}
                step4_entry_lock = step4_entry_locks.setdefault(
                    canonical_symbol, asyncio.Lock(),
                )
                await entry_stack.enter_async_context(step4_entry_lock)

                # Intents can be evaluated concurrently before an earlier
                # simulated fill updates the position state. Recheck under
                # the lock immediately before submitting the order.
                current_position = sm.current_position
                current_position_active = bool(
                    current_position is not None
                    and getattr(current_position, "is_active", False)
                )
                if current_position_active or sm.status in (
                    PositionStatus.OPEN, PositionStatus.CLOSING,
                ):
                    logger.info(
                        "🛡️ [STEP4_DUPLICATE_ENTRY_BLOCKED] symbol=%s side=%s reason=POSITION_ACTIVE_AT_SUBMIT",
                        symbol, intent.side.value if intent.side else "",
                    )
                    return
                if not (
                    same_bar_pivot_flip
                    or is_new_core_cycle_after_exit
                    or lobster_htf_reversal_bypass
                    or lobster_mapped_turn_reversal
                    or post_exit_same_side_authorized
                    or is_lobster_5m_state_entry
                ):
                    if lobster_post_exit_reversal_ready:
                        allowed_at_submit, submit_block_reason = (
                            True, "AUTHORIZED_LOBSTER_POST_EXIT_1M_COOLDOWN",
                        )
                    else:
                        allowed_at_submit, submit_block_reason = sm.can_open(intent.side)
                    if not allowed_at_submit:
                        logger.info(
                            "🛡️ [STEP4_DUPLICATE_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                            symbol,
                            intent.side.value if intent.side else "",
                            submit_block_reason,
                        )
                        audit_entry_block(
                            "POSITION_STATE_AT_SUBMIT",
                            str(submit_block_reason),
                            intent.side.value if intent.side else "NONE",
                        )
                        return

                if isinstance(getattr(engine, "account", None), PaperAccount):
                    from core.services.paper_entry_guard import paper_cross_ledger_entry_problem

                    cross_problem = paper_cross_ledger_entry_problem(engine.account, symbol)
                    if cross_problem:
                        logger.info(
                            "🛡️ [STEP4_CROSS_LEDGER_ENTRY_BLOCKED] symbol=%s side=%s reason=%s",
                            symbol, intent.side.value if intent.side else "", cross_problem,
                        )
                        audit_entry_block(
                            "CROSS_LEDGER",
                            str(cross_problem),
                            intent.side.value if intent.side else "NONE",
                        )
                        return
                    engine.account._step4_entry_in_progress.add(canonical_symbol)

                # 最高開多防火牆（規則 1-5）：Step 4 送出 龙虾/USDT 開多前最終不可繞過驗證
                from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                if lobster_5m_policy_enabled(symbol) and intent.side == Side.LONG:
                    from core.services.entry_firewall import (
                        evaluate_lobster_long_entry_firewall,
                    )
                    from core.services.post_exit_reentry_guard import (
                        record_lobster_entry_1m_bar,
                    )
                    _fw_frame_3m = (intent.extra or {}).get("frame_3m")
                    if _fw_frame_3m is None and isinstance(getattr(frame, "attrs", None), dict):
                        _fw_frame_3m = frame.attrs.get("df_3m")
                    _fw_open_orders_count = None
                    _fw_acct = getattr(engine, "account", None)
                    if (
                        _fw_acct is not None
                        and hasattr(_fw_acct, "last_sync_at")
                        and getattr(_fw_acct, "exchange", None) is not None
                        and callable(getattr(_fw_acct.exchange, "fetch_open_orders", None))
                    ):
                        try:
                            _ex_orders = await _fw_acct.exchange.fetch_open_orders(
                                to_binance_usdm_symbol(symbol)
                            )
                            _fw_open_orders_count = len(_ex_orders or [])
                        except Exception:
                            _fw_open_orders_count = 1
                    _fw_ok, _fw_reason, _fw_details = evaluate_lobster_long_entry_firewall(
                        _fw_acct,
                        symbol,
                        frame,
                        float(quote),
                        frame_3m=_fw_frame_3m,
                        state_machine=sm,
                        wait_authority=getattr(engine, "wait_entry_authority", None),
                        open_orders_count=_fw_open_orders_count,
                        now_ms=_entry_quote_timestamp,
                        current_bar_open_ms=current_bar_open_ms,
                    )
                    if not _fw_ok:
                        if isinstance(_fw_acct, PaperAccount):
                            _clear_lobster_entry_progress(engine, symbol)
                            _fw_acct._step4_entry_in_progress.discard(canonical_symbol)
                        logger.warning(
                            "🛡️ [STEP4_LOBSTER_LONG_FIREWALL_VETO] symbol=%s reason=%s details=%s",
                            symbol, _fw_reason, _fw_details,
                        )
                        audit_entry_block(
                            "LOBSTER_LONG_FIREWALL",
                            str(_fw_reason),
                            "LONG",
                            entry_details=_fw_details,
                        )
                        return
                    # 同根 1M K 線最多允許觸發一次開倉動作（先鎖定再送單）
                    record_lobster_entry_1m_bar(
                        _fw_acct,
                        symbol,
                        "LONG",
                        current_bar_open_ms,
                        state_machine=sm,
                    )

                try:
                    result = await gateway.execute_intent(intent, position=sm.current_position, current_price=quote)
                except Exception:
                    # Keep the in-progress marker after an unknown gateway outcome.
                    raise
                if not result.success and _order_result_requires_reconciliation(result):
                    _mark_execution_reconciliation_required(
                        sm, getattr(engine, "account", None), symbol, result,
                        persist_enabled,
                    )
                elif isinstance(getattr(engine, "account", None), PaperAccount) and not result.success:
                    _clear_lobster_entry_progress(engine, symbol)
                    engine.account._step4_entry_in_progress.discard(canonical_symbol)
                if result.success:
                    exec_guard.record_open()
                    sl_order_id = result.raw_response.get("stop_loss_order_id")
                    position_id = uuid.uuid4().hex
                    entry_price = float(result.price or intent.price)
                    entry_timestamp_ms = int(result.timestamp_ms or now_ms)
                    initial_margin = (
                        float(result.qty) * entry_price / max(entry_leverage, 1.0)
                    )
                    entry_fee = float(result.qty) * entry_price * TAKER_FEE_RATE
                    from core.services.exits.hard_stop_service import POSITION_HARD_STOPS_ENABLED
                    sl_price_for_pos = (
                        float(intent.suggested_sl_price)
                        if (POSITION_HARD_STOPS_ENABLED and intent.suggested_sl_price and float(intent.suggested_sl_price) > 0)
                        else None
                    )
                    lobster_signal = (intent.extra or {}).get("lobster_dual_track_entry", {})
                    lobster_trend_id = (
                        str(lobster_signal.get("trend_id") or "")
                        if is_lobster_mapped_turn_entry
                        and isinstance(lobster_signal, dict) else ""
                    )
                    previous_wave_id = str(getattr(sm, "wave_id", "") or "")
                    if lobster_trend_id:
                        wave_id_val = lobster_trend_id
                        same_lobster_wave = previous_wave_id == lobster_trend_id
                        next_reentry_count = (
                            int(getattr(sm, "re_entry_count_in_wave", 0) or 0) + 1
                            if same_lobster_wave else 0
                        )
                    else:
                        wave_id_val = previous_wave_id
                        next_reentry_count = (
                            int(getattr(sm, "re_entry_count_in_wave", 0) or 0) + 1
                            if (is_profit_lock_reentry or is_same_wave_reentry)
                            else (0 if is_pivot_flip_intent else int(getattr(sm, "re_entry_count_in_wave", 0) or 0))
                        )
                    extra = {
                        "stop_loss_order_id": sl_order_id,
                        "entry_reason": intent.reason,
                        "entry_atr": float(inp.atr),
                        "signal_atr": float(inp.atr),
                        "initial_sl": sl_price_for_pos,
                        "initial_risk": abs(entry_price - float(sl_price_for_pos)) if sl_price_for_pos else 0.0,
                        "account_balance": float(paper_tracker.current_balance),
                        "position_id": position_id,
                        "position_uid": position_id,
                        "turbo_peak_trailing": {
                            "position_uid": position_id,
                            "peak_price": entry_price,
                            "trailing_armed": False,
                        },
                        "entry_candle_open_time_ms": current_bar_open_ms,
                        "entry_candle_open_ts": current_bar_open_ms // 1000 if current_bar_open_ms else None,
                        "initial_margin": initial_margin,
                        "entry_fee": entry_fee,
                        "peak_net_roi": 0.0,
                        "locked_roi_floor": 0.0,
                        "wave_id": wave_id_val,
                        "re_entry_count_in_wave": next_reentry_count,
                        "lobster_trend_id": lobster_trend_id or None,
                        "lobster_signal_id": lobster_signal.get("signal_id") if lobster_trend_id else None,
                        "lobster_entry_track": lobster_signal.get("entry_track") if lobster_trend_id else None,
                        "lobster_entry_candle_color": lobster_signal.get("candle_color") if lobster_trend_id else None,
                        "lobster_entry_candle_open": lobster_signal.get("candle_open") if lobster_trend_id else None,
                        "lobster_entry_candle_close": lobster_signal.get("candle_close") if lobster_trend_id else None,
                        "lobster_entry_candle_high": lobster_signal.get("candle_high") if lobster_trend_id else None,
                        "lobster_entry_candle_low": lobster_signal.get("candle_low") if lobster_trend_id else None,
                        # ── [TICK_HARD_STOP] 開倉時計算結構防守位 ──
                        "stop_structure_price": __import__(
                            "core.services.exits.tick_hard_stop", fromlist=["compute_stop_structure_price"]
                        ).compute_stop_structure_price(
                            side=intent.side.value,
                            current_price=entry_price,
                            df_1m=frame,
                            kc_middle=float(
                                ((getattr(frame, "attrs", {}) or {}).get("htf_trend_summary") or {}).get("5m", {}).get("mid")
                                if isinstance(((getattr(frame, "attrs", {}) or {}).get("htf_trend_summary") or {}).get("5m"), dict)
                                else (getattr(inp, "ema20", 0.0) or 0.0)
                            ),
                        ),
                        "peak_net_roe": 0.0,  # 累計最高 ROE（毫秒級追蹤，用於保本啟動）
                    }
                    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                    if lobster_5m_policy_enabled(symbol):
                        for obsolete_key in (
                            "partial_tp_done", "partial_tp_skipped_min_notional",
                            "partial_tp_reason", "partial_tp_breakeven_stop",
                            "partial_tp_closed_qty", "partial_tp_fill_price",
                            "profit_lock_floor", "trailing_stop_price",
                            "peak_profit_lock_price", "peak_net_roi",
                            "locked_roi_floor", "peak_net_roe", "turbo_peak_trailing",
                        ):
                            extra.pop(obsolete_key, None)
                        intent.suggested_tp_price = 0.0
                    snapshot_data = {
                        "symbol": symbol,
                        "side": intent.side.value,
                        "status": PositionStatus.OPEN.value,
                        "entry_price": entry_price,
                        "qty": float(result.qty),
                        "leverage": entry_leverage,
                        "margin": round(initial_margin, 8),
                        "mark_price": entry_price,
                        "unrealized_pnl": 0.0,
                        "open_timestamp_ms": entry_timestamp_ms,
                        "stop_loss_price": sl_price_for_pos,
                        "take_profit_price": float(intent.suggested_tp_price),
                        "extra": extra,
                    }
                    paper_tracker.on_open(
                        symbol=symbol,
                        side=intent.side.value,
                        entry_price=entry_price,
                        qty=result.qty,
                        open_fee=entry_fee,
                        reason=f"OPEN_{intent.side.value}",
                        extra={
                            "entry_reason": intent.reason,
                            "position_snapshot": snapshot_data,
                        },
                        position_id=position_id,
                        position_uid=position_id,
                        trade_uid=f"{position_id}:OPEN",
                        transaction_id=getattr(result, "order_id", None) or position_id,
                        wave_id=wave_id_val or None,
                        re_entry_count_in_wave=next_reentry_count,
                    )
                    sm.re_entry_count_in_wave = next_reentry_count
                    sm.position_uid = position_id
                    sm.on_entry(
                        side=intent.side,
                        entry_price=entry_price,
                        qty=result.qty,
                        leverage=entry_leverage,
                        margin=round(initial_margin, 8),
                        stop_loss_price=sl_price_for_pos,
                        take_profit_price=intent.suggested_tp_price,
                        timestamp_ms=entry_timestamp_ms,
                        extra=extra,
                    )
                    if lobster_5m_policy_enabled(symbol):
                        opened_5m_bar = int(
                            (intent.extra or {}).get("lobster_entry_5m_bar_open_ms", 0) or 0
                        )
                        if opened_5m_bar > 0:
                            sm.last_lobster_5m_entry_bar_ms = opened_5m_bar
                    if lobster_5m_policy_enabled(symbol) and isinstance(sm.current_position.extra, dict):
                        for obsolete_key in (
                            "partial_tp_done", "partial_tp_skipped_min_notional",
                            "partial_tp_reason", "partial_tp_breakeven_stop",
                            "partial_tp_closed_qty", "partial_tp_fill_price",
                            "profit_lock_floor", "trailing_stop_price",
                            "peak_profit_lock_price", "peak_net_roi", "locked_roi_floor",
                            "peak_net_roe", "turbo_peak_trailing",
                        ):
                            sm.current_position.extra.pop(obsolete_key, None)
                    sm.wave_trade_count = getattr(sm, "wave_trade_count", 0) + 1
                    if persist_enabled:
                        sm.save()
                        from core.services.unified_execution_saga import _sync_paper_account_open
                        _sync_paper_account_open(
                            getattr(engine, "account", None),
                            symbol,
                            side=intent.side.value,
                            entry_price=entry_price,
                            qty=result.qty,
                            leverage=entry_leverage,
                            margin=initial_margin,
                            position_uid=position_id,
                            open_timestamp_ms=entry_timestamp_ms,
                            tracker_balance=paper_tracker.current_balance,
                            persist=True,
                        )
                    if exec_store is not None:
                        try:
                            cas = exec_store.get_cas_state(symbol)
                            exec_store.update_cas_state(
                                symbol,
                                expected_revision=int(cas["revision"]),
                                position_uid=position_id,
                                side=intent.side.value,
                                status="OPEN",
                                wave_id=wave_id_val,
                                re_entry_count_in_wave=next_reentry_count,
                            )
                        except Exception:
                            pass
                    if isinstance(getattr(engine, "account", None), PaperAccount):
                        engine.account._step4_entry_in_progress.discard(canonical_symbol)
                    logger.info(
                        "⚡ [STEP4_DRY_RUN_OPEN] symbol=%s side=%s price=%.6f sl=%.6f tp=%.6f notional=%.2f bal=%.2f reason=%s status=%s sl_order_id=%s",
                        symbol, intent.side.value if intent.side else "", entry_price,
                        float(sl_price_for_pos or 0.0), intent.suggested_tp_price, dynamic_notional, paper_tracker.current_balance,
                        intent.reason, sm.status.value, sl_order_id or "NONE",
                    )

        elif intent.is_close:
            if _step4_close_pivot_veto(
                engine,
                symbol,
                frame,
                intent.reason,
                position_before.side.value,
                position=position_before,
                current_price=intent.price,
            ):
                return
            # 狀態同步（規則 5）：「陽線（綠K）不平多、陰線（紅K）不平空」平倉防護，
            # 被擋下時直接 return，絕不錯誤觸發平倉完成或冷卻鎖死！
            reason_upper_pre = str(intent.reason or "").upper()
            is_urgent_or_manual_close = (
                "MANUAL" in reason_upper_pre
                or "手動" in str(intent.reason or "")
                or any(
                    tok in reason_upper_pre
                    for tok in (
                        "CIRCUIT_BREAKER", "HARD_STOP", "STOP_LOSS",
                        "WATERFALL", "EMERGENCY", "INTRABAR_2ATR_SPIKE",
                    )
                )
            )
            if (
                lobster_policy_active
                and not is_urgent_or_manual_close
                and position_before is not None
                and frame is not None
                and not frame.empty
            ):
                from core.services.candle_data import closed_entry_candles as _closed_for_exit_color

                _c_df = _closed_for_exit_color(frame)
                _last_c = _c_df.iloc[-1] if not _c_df.empty else frame.iloc[-1]
                _c_o = float(_last_c.get("open", 0.0) or 0.0)
                _c_c = float(_last_c.get("close", 0.0) or 0.0)
                _live_r = frame.iloc[-1]
                _live_o = float(_live_r.get("open", 0.0) or 0.0)
                _live_is_unclosed = not bool(_live_r.get("is_closed", True))
                _q_px = float(quote or 0.0)
                _blocked_by_color = False
                if position_before.side == Side.LONG and (
                    (_c_o > 0 and _c_c > _c_o)
                    or (_live_is_unclosed and _live_o > 0 and _q_px > _live_o)
                ):
                    _blocked_by_color = True
                elif position_before.side == Side.SHORT and (
                    (_c_o > 0 and _c_c < _c_o)
                    or (_live_is_unclosed and _live_o > 0 and _q_px < _live_o)
                ):
                    _blocked_by_color = True
                if _blocked_by_color:
                    # 清除暫存 pending_reason，不更動冷卻狀態，維持持倉 OPEN
                    from core.services.lobster_kc_exit_monitor import LOBSTER_EXIT_STATE_KEY
                    if isinstance(getattr(position_before, "extra", None), dict):
                        _mon_st = position_before.extra.get(LOBSTER_EXIT_STATE_KEY)
                        if isinstance(_mon_st, dict) and _mon_st.get("pending_reason"):
                            _mon_st["pending_reason"] = ""
                    logger.info(
                        "🛡️ [STEP4_CANDLE_COLOR_CLOSE_BLOCKED] symbol=%s side=%s reason=%s closed_o=%.6f closed_c=%.6f live_o=%.6f quote=%.6f — 陽線不平多/陰線不平空，不觸發冷卻",
                        symbol, position_before.side.value, intent.reason,
                        _c_o, _c_c, _live_o, _q_px,
                    )
                    return
            current_pos_amt = (
                float(sm.current_position.qty)
                if sm.current_position and sm.current_position.is_active
                else 0.0
            )
            reason_upper = str(intent.reason or "").upper()
            is_emergency_exit = any(
                token in reason_upper
                for token in (
                    "EXIT_BY_EXTREME_WATERFALL",
                    "P1秒級暴力反向插針熔斷",
                    "EMERGENCY",
                    "CIRCUIT_BREAKER",
                    "WATERFALL",
                    "PEAK_PROFIT_LOCK",
                )
            )
            guard_ok, guard_reason = exec_guard.can_close(
                current_pos_amt,
                is_emergency=is_emergency_exit,
            )
            if not guard_ok:
                logger.info(
                    "🛡️ [STEP4_EXEC_GUARD_CLOSE_BLOCKED] symbol=%s reason=%s intent_reason=%s",
                    symbol, guard_reason, intent.reason,
                )
                return

            from core.paper_account import PaperAccount
            paper_midline_evidence = None
            paper_midline_guard_applied = False
            paper_midline_skip_reason = None
            if isinstance(getattr(engine, "account", None), PaperAccount):
                from core.gates.holding_protection_gate import is_safety_exit_reason
                from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason

                is_hard_disaster_stop = (
                    "HARD_STOP" in reason_upper
                    or "CIRCUIT_BREAKER" in reason_upper
                    or "STOP_LOSS" in reason_upper
                    or "BREAKEVEN_STOP" in reason_upper
                    or "MANUAL" in reason_upper
                    or "TURBO_PEAK_TRAILING_EXIT" in reason_upper
                    or "PEAK_PROFIT_LOCK" in reason_upper
                )
                is_partial_take_profit = (
                    intent.intent_type == IntentType.CLOSE_PARTIAL
                    and reason_upper == "LOBSTER_PARTIAL_TAKE_PROFIT_50"
                )
                from core.services.lobster_5m_policy import LOBSTER_TREND_EXIT_REASONS
                is_lobster_kc_exit = reason_upper in LOBSTER_TREND_EXIT_REASONS
                is_tp_or_sl = any(k in reason_upper for k in ("TAKE_PROFIT", "STOP_LOSS", "PROFIT_LOCK"))
                is_staged_lock = is_profit_lock_reason(intent.reason) or intent.reason == "EXIT_BY_GROSS_STAGED_PROFIT_LOCK"
                is_emergency = (
                    is_safety_exit_reason(intent.reason)
                    or "HARD_STOP" in reason_upper
                    or "WATERFALL" in reason_upper
                    or "OPPOSITE_KC_BAND_BREACH" in reason_upper
                    or "CIRCUIT_BREAKER" in reason_upper
                )

                # 開倉後，只要中軌及大週期沒變方向就不要平倉（僅保留極端硬止損與手動平倉）
                if not is_hard_disaster_stop and not is_partial_take_profit and not is_lobster_kc_exit:
                    pos_side = sm.current_position.side.value if sm.current_position else ""
                    from core.services.candle_data import kc_midline_exit_hold_evidence

                    paper_midline_guard_applied = True
                    paper_midline_evidence = kc_midline_exit_hold_evidence(
                        frame,
                        pos_side,
                        slope_only=True,
                    )
                    macro_aligned = (
                        (pos_side == "LONG" and curr_macro_trend in ("BULLISH", "UPTREND"))
                        or (pos_side == "SHORT" and curr_macro_trend in ("BEARISH", "DOWNTREND"))
                    )
                    midline_unchanged = bool(paper_midline_evidence.get("hold"))
                    should_hold = midline_unchanged or macro_aligned
                    logger.info(
                        "📋 [STEP4_PAPER_EXIT_MIDLINE_AUDIT] symbol=%s side=%s reason=%s applied=true decision=%s midline_hold=%s macro_aligned=%s macro_trend=%s evidence=%s",
                        symbol,
                        pos_side,
                        intent.reason,
                        "HOLD" if should_hold else "ALLOW",
                        midline_unchanged,
                        macro_aligned,
                        curr_macro_trend,
                        paper_midline_evidence,
                    )
                    if should_hold:
                        logger.info(
                            "🛡️ [STEP4_KC_MIDLINE_OR_MACRO_EXIT_BLOCKED] symbol=%s side=%s reason=%s midline_hold=%s macro_aligned=%s macro_trend=%s",
                            symbol,
                            pos_side,
                            intent.reason,
                            midline_unchanged,
                            macro_aligned,
                            curr_macro_trend,
                        )
                        return
                else:
                    if is_lobster_kc_exit:
                        paper_midline_skip_reason = "LOBSTER_1M_KC_EXIT"
                    elif is_tp_or_sl:
                        paper_midline_skip_reason = "TAKE_PROFIT_OR_STOP_LOSS"
                    elif is_safety_exit_reason(intent.reason) or is_profit_lock_reason(intent.reason):
                        paper_midline_skip_reason = "SAFETY_EXIT_OR_PROFIT_LOCK"
                    else:
                        paper_midline_skip_reason = "MANUAL_EXIT"
                    logger.info(
                        "📋 [STEP4_PAPER_EXIT_MIDLINE_AUDIT] symbol=%s side=%s reason=%s applied=false skip_reason=%s",
                        symbol,
                        sm.current_position.side.value if sm.current_position else "",
                        intent.reason,
                        paper_midline_skip_reason,
                    )

            from core.paper_account import PaperAccount
            from core.symbol_aliases import to_canonical_display_symbol

            close_symbol_key = to_canonical_display_symbol(symbol)
            close_in_progress = getattr(engine, "_step4_close_in_progress", None)
            if not isinstance(close_in_progress, set):
                close_in_progress = engine._step4_close_in_progress = set()
            engine.account._step4_close_in_progress = close_in_progress
            if close_symbol_key in close_in_progress:
                logger.info(
                    "STEP4_CLOSE_IN_FLIGHT_DEDUP symbol=%s reason=%s",
                    symbol, intent.reason,
                )
                return
            close_in_progress.add(close_symbol_key)
            is_lobster_kc_exit = str(intent.reason or "").startswith((
                "EXIT_BY_LOBSTER_1M_KC_",
                "EXIT_BY_LOBSTER_3M_KC_",
            ))
            if (
                is_lobster_kc_exit
                and sm.current_position is not None
                and isinstance(sm.current_position.extra, dict)
            ):
                sm.current_position.extra["htf_exit_state"] = "EXIT_EXECUTING"
                if persist_enabled:
                    sm.save()
            sm.on_close_initiated()
            try:
                result = await gateway.execute_intent(intent, position=sm.current_position, current_price=quote)
            except Exception:
                # Keep CLOSING and the in-progress marker after an unknown outcome.
                raise
            if not result.success:
                if _order_result_requires_reconciliation(result):
                    _mark_execution_reconciliation_required(
                        sm, getattr(engine, "account", None), symbol, result,
                        persist_enabled,
                    )
                else:
                    if sm.current_position:
                        sm.status = PositionStatus.OPEN
                        sm.current_position.status = PositionStatus.OPEN
                        if is_lobster_kc_exit and isinstance(sm.current_position.extra, dict):
                            sm.current_position.extra["htf_exit_state"] = "EXIT_FAILED"
                            if persist_enabled:
                                sm.save()
                    if close_in_progress is not None:
                        close_in_progress.discard(close_symbol_key)
            if result.success:
                if intent.intent_type == IntentType.CLOSE_PARTIAL:
                    if sm.current_position:
                        original_qty = float(sm.current_position.qty)
                        filled_qty = float(
                            getattr(result, "filled_qty", 0.0)
                            or getattr(result, "qty", 0.0)
                        )
                        fill_price = float(getattr(result, "price", 0.0) or intent.price)
                        if (
                            not math.isfinite(filled_qty)
                            or not math.isfinite(fill_price)
                            or filled_qty <= 0
                            or filled_qty >= original_qty
                            or fill_price <= 0
                        ):
                            _mark_execution_reconciliation_required(
                                sm, getattr(engine, "account", None), symbol,
                                result, persist_enabled,
                            )
                            return
                        diff = (
                            (fill_price - sm.current_position.entry_price)
                            if sm.current_position.side == Side.LONG
                            else (sm.current_position.entry_price - fill_price)
                        )
                        close_qty = filled_qty
                        partial_pnl = diff * close_qty
                        entry_extra = sm.current_position.extra or {}
                        position_id = entry_extra.get("position_uid") or entry_extra.get("position_id")
                        remaining_qty = original_qty - close_qty
                        remaining_extra = dict(entry_extra)
                        remaining_extra["outer_tp_hit"] = True
                        remaining_extra["partial_tp_done"] = True
                        remaining_extra["partial_tp_closed_qty"] = close_qty
                        remaining_extra["partial_tp_fill_price"] = fill_price
                        remaining_extra["partial_tp_reason"] = str(intent.reason)
                        raw_response = result.raw_response if isinstance(result.raw_response, dict) else {}
                        adjusted_stop_id = raw_response.get("adjusted_stop_loss_order_id")
                        if adjusted_stop_id:
                            remaining_extra["stop_loss_order_id"] = adjusted_stop_id
                        remaining_snapshot = sm.current_position.to_dict()
                        remaining_snapshot.update(
                            qty=remaining_qty,
                            status=PositionStatus.OPEN.value,
                            extra=remaining_extra,
                        )
                        if intent.suggested_sl_price > 0:
                            remaining_snapshot["stop_loss_price"] = intent.suggested_sl_price
                        paper_tracker.on_realized_pnl(
                            symbol=symbol,
                            side=sm.current_position.side.value,
                            entry_price=sm.current_position.entry_price,
                            exit_price=fill_price,
                            qty=close_qty,
                            realized_pnl=partial_pnl,
                            reason=intent.reason,
                            extra={
                                "action": "CLOSE_PARTIAL",
                                "close_ratio": intent.close_ratio,
                                "open_timestamp_ms": sm.current_position.open_timestamp_ms,
                                "entry_reason": entry_extra.get("entry_reason", ""),
                                "position_snapshot": remaining_snapshot,
                            },
                            close_fee=close_qty * fill_price * TAKER_FEE_RATE,
                            position_id=position_id,
                            trade_uid=(
                                f"{position_id}:PARTIAL:{result.order_id or result.timestamp_ms}"
                                if position_id else None
                            ),
                        )
                        sm.current_position.qty = remaining_qty
                        sm.current_position.extra = remaining_extra
                        if intent.suggested_sl_price > 0:
                            sm.current_position.stop_loss_price = intent.suggested_sl_price
                    if persist_enabled:
                        sm.save()
                    from core.paper_account import PaperAccount
                    if isinstance(getattr(engine, "account", None), PaperAccount):
                        from core.symbol_aliases import to_canonical_display_symbol
                        canon_sym = to_canonical_display_symbol(symbol)
                        for k, p in list(engine.account.positions.items()):
                            if to_canonical_display_symbol(k) == canon_sym:
                                p["qty"] = float(sm.current_position.qty) if sm.current_position else 0.0
                                p["margin"] = round(p["qty"] * float(p.get("entry_price", 0.0)) / max(entry_leverage, 1.0), 4)
                        if intent.suggested_sl_price > 0:
                            p["sl"] = float(intent.suggested_sl_price)
                            p["stop_loss_price"] = float(intent.suggested_sl_price)
                        p["partial_tp_done"] = True
                        remaining_margins = sum(
                            float(p.get("margin", 0.0)) for p in engine.account.positions.values()
                        )
                        engine.account.balance = max(0.0, float(paper_tracker.current_balance) - remaining_margins)
                        engine.account.available_balance = engine.account.get_available_balance()
                        try:
                            engine.account.save_state()
                        except Exception:
                            pass
                    logger.info(
                        "⚡ [STEP4_DRY_RUN_PARTIAL_CLOSE] symbol=%s ratio=%.2f price=%.6f reason=%s remaining_qty=%.4f bal=%.2f",
                        symbol, intent.close_ratio, intent.price, intent.reason,
                        sm.current_position.qty if sm.current_position else 0.0, paper_tracker.current_balance,
                    )
                    if sm.current_position:
                        sm.status = PositionStatus.OPEN
                        sm.current_position.status = PositionStatus.OPEN
                    if close_in_progress is not None:
                        close_in_progress.discard(close_symbol_key)
                elif intent.intent_type == IntentType.CLOSE_ALL:
                    realized_pnl = 0.0
                    if sm.current_position:
                        diff = (
                            (intent.price - sm.current_position.entry_price)
                            if sm.current_position.side == Side.LONG
                            else (sm.current_position.entry_price - intent.price)
                        )
                        realized_pnl = diff * sm.current_position.qty
                        entry_extra = sm.current_position.extra or {}
                        position_id = entry_extra.get("position_uid") or entry_extra.get("position_id")
                        close_fee = sm.current_position.qty * intent.price * TAKER_FEE_RATE
                        init_margin = float(entry_extra.get("initial_margin") or sm.current_position.margin or 0.0)
                        entry_fee_val = float(entry_extra.get("entry_fee") or 0.0)
                        net_roi_pct = ((realized_pnl - entry_fee_val - close_fee) / init_margin * 100.0) if init_margin > 0 else 0.0
                        take_profit_reason = (
                            str(intent.reason or "NONE")
                            if (realized_pnl > 0 or any(tok in str(intent.reason or "").upper() for tok in ("PROFIT", "BREAKEVEN", "HTF", "TAKE_PROFIT")))
                            else "NONE"
                        )
                        paper_tracker.on_realized_pnl(
                            symbol=symbol,
                            side=sm.current_position.side.value,
                            entry_price=sm.current_position.entry_price,
                            exit_price=intent.price,
                            qty=sm.current_position.qty,
                            realized_pnl=realized_pnl,
                            reason=intent.reason,
                            extra={
                                "action": "CLOSE_ALL",
                                "open_timestamp_ms": sm.current_position.open_timestamp_ms,
                                "entry_reason": entry_extra.get("entry_reason", ""),
                                "take_profit_reason": take_profit_reason,
                                "kc_midline_guard_applied": paper_midline_guard_applied,
                                "kc_midline_guard_skip_reason": paper_midline_skip_reason,
                                "kc_midline_exit_evidence": paper_midline_evidence,
                                **({"lobster_kc_exit_state": "EXIT_COMPLETED"} if is_lobster_kc_exit else {}),
                                **({"turbo_peak_trailing": turbo_exit_evidence}
                                   if turbo_exit_evidence else {}),
                            },
                            close_fee=close_fee,
                            position_id=position_id,
                            position_uid=position_id,
                            trade_uid=f"{position_id}:CLOSE" if position_id else None,
                            net_roi=round(net_roi_pct, 4),
                            wave_id=str(getattr(sm, "wave_id", "") or "") or None,
                            re_entry_count_in_wave=int(getattr(sm, "re_entry_count_in_wave", 0) or 0),
                        )
                    else:
                        take_profit_reason = (
                            str(intent.reason or "NONE")
                            if (realized_pnl > 0 or any(tok in str(intent.reason or "").upper() for tok in ("PROFIT", "BREAKEVEN", "HTF", "TAKE_PROFIT")))
                            else "NONE"
                        )
                    closed_side = sm.current_position.side.value if sm.current_position else ""
                    sm.on_close_completed(realized_pnl=realized_pnl, reason=intent.reason, exit_price=intent.price)
                    sm.take_profit_reason = take_profit_reason
                    sm.last_exit_candle_ts = int(current_bar_open_ms or 0)
                    if current_bar_open_ms:
                        sm.last_exit_5m_bar_ms = (int(current_bar_open_ms) // 300_000) * 300_000
                    try:
                        from core.gates.htf_trend_lock import htf_direction, htf_frame_direction
                        _attrs_cl = getattr(frame, "attrs", {}) or {}
                        sm.last_exit_5m_trend = str(htf_direction(frame, frame_5m=_attrs_cl.get("df_5m"), frame_15m=None) or "")
                        sm.last_exit_15m_trend = htf_frame_direction(_attrs_cl.get("df_15m"), "15m")
                    except Exception:
                        pass
                    sm.position_uid = ""
                    exec_guard.record_close(closed_side)
                    # 同步寫入 post_exit_reentry_guard（含平倉價、方向與平倉時間，確保路徑 A/B 與 2 根同向冷卻同步）
                    if hasattr(engine, "account") and engine.account is not None and closed_side in ("LONG", "SHORT"):
                        from core.services.post_exit_reentry_guard import record_post_exit_1m_lock
                        record_post_exit_1m_lock(
                            engine.account,
                            symbol,
                            closed_side,
                            intent.reason,
                            int(getattr(sm, "last_closed_timestamp_ms", 0) or now_ms),
                            exit_price=float(intent.price or 0.0),
                        )
                    if persist_enabled:
                        sm.save()
                    if exec_store is not None:
                        try:
                            cas = exec_store.get_cas_state(symbol)
                            exec_store.update_cas_state(
                                symbol,
                                expected_revision=int(cas["revision"]),
                                position_uid="",
                                side="",
                                status="NONE",
                                last_exit_reason=str(intent.reason or ""),
                                last_exit_candle_ts=int(current_bar_open_ms or 0),
                            )
                        except Exception:
                            pass

                    # 徹底同步並清除 engine.account 上的部位，防止下一個 tick 被當作幽靈部位再次復活
                    if hasattr(engine, "account") and engine.account is not None:
                        from core.symbol_aliases import is_lobster_symbol, to_canonical_display_symbol
                        canon_sym = to_canonical_display_symbol(symbol)
                        if is_lobster_symbol(symbol):
                            _clear_lobster_entry_progress(engine, symbol)
                        acct_positions = getattr(engine.account, "positions", None)
                        if isinstance(acct_positions, dict):
                            acct_positions.pop(symbol, None)
                            for k in list(acct_positions.keys()):
                                if to_canonical_display_symbol(k) == canon_sym:
                                    acct_positions.pop(k, None)
                        if hasattr(engine.account, "position_meta") and isinstance(engine.account.position_meta, dict):
                            engine.account.position_meta.pop(symbol, None)

                        # 同步 PaperAccount 餘額與損益，嚴防保證金於平倉時被丟棄導致帳戶餘額縮水
                        from core.paper_account import PaperAccount
                        if isinstance(engine.account, PaperAccount):
                            remaining_margins = sum(
                                float(p.get("margin", 0.0)) for p in getattr(engine.account, "positions", {}).values()
                            )
                            engine.account.balance = max(0.0, float(paper_tracker.current_balance) - remaining_margins)
                            engine.account.available_balance = engine.account.get_available_balance()
                            engine.account.realized_pnl = float(paper_tracker.current_balance - paper_tracker.initial_balance)
                            if hasattr(engine.account, "last_closed_at") and isinstance(engine.account.last_closed_at, dict):
                                engine.account.last_closed_at[symbol] = time.time()
                            if hasattr(engine.account, "last_closed_side") and isinstance(engine.account.last_closed_side, dict):
                                engine.account.last_closed_side[symbol] = closed_side
                            try:
                                engine.account.save_state()
                            except Exception:
                                pass

                    logger.info(
                        "⚡ [STEP4_DRY_RUN_CLOSE_ALL] symbol=%s price=%.6f realized_pnl=%.4f bal=%.2f peak=%.2f max_dd=%.2f%% reason=%s status=%s cooldown_left=%d",
                        symbol, intent.price, realized_pnl, paper_tracker.current_balance, paper_tracker.peak_balance,
                        paper_tracker.max_drawdown_pct * 100, intent.reason, sm.status.value, sm.cooldown_remaining_bars,
                    )
                    # ── [TREND_REVERSAL_COOLDOWN_EXEMPT] 大週期反轉豁免冷卻 ──
                    # 若平倉原因為大週期趨勢真正反轉（HTF_CYCLE_END / DUAL_TREND_REVERSAL），
                    # 豁免冷卻並重置 re_entry_count_in_wave，讓反手窗口立刻生效
                    _close_reason_upper = str(intent.reason or "").upper()
                    _is_trend_reversal_exit = any(tok in _close_reason_upper for tok in (
                        "STATE_C_REVERSAL", "DUAL_TREND_REVERSAL", "TREND_REVERSAL",
                        "HTF_CYCLE_END_REVERSAL", "REVERSAL_TO_LONG", "REVERSAL_TO_SHORT",
                        "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
                        "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
                        "EXIT_BY_LOBSTER_1M_KC_LONG_BODY_FAST",
                        "EXIT_BY_LOBSTER_1M_KC_MEDIUM_2BAR",
                        "EXIT_BY_LOBSTER_1M_KC_SMALL_3BAR",
                        "EXIT_BY_LOBSTER_3M_KC_MIDLINE_BREAK",
                    ))
                    if _is_trend_reversal_exit:
                        sm.cooldown_remaining_bars = 0
                        sm.re_entry_count_in_wave = 0
                        logger.info(
                            "🔄 [TREND_REVERSAL_COOLDOWN_EXEMPT] symbol=%s — 大週期趨勢反轉，豁免冷卻並重置波段計數",
                            symbol,
                        )
                    if close_in_progress is not None:
                        close_in_progress.discard(close_symbol_key)
                    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
                    if (
                        _allow_lobster_immediate_flip
                        and _is_trend_reversal_exit
                        and closed_side in ("LONG", "SHORT")
                        and lobster_5m_policy_enabled(symbol)
                    ):
                        logger.info(
                            "LOBSTER_5M_STATE_REEVALUATE_AFTER_CLOSE symbol=%s closed=%s bar=%s",
                            symbol, closed_side,
                            (intent.indicators.get("closed_5m_kc_trend_end") or {}).get("bar_id"),
                        )
                        await _run_step4_dry_run_pipeline(
                            engine, symbol, frame, quote,
                            _allow_lobster_immediate_flip=False,
                        )


def _step4_close_pivot_veto(
    engine, symbol, frame, reason, held_side, position=None, current_price=None,
):
    """Enforce the native 5m trend exit authority and entry-bar safety lock."""
    try:
        if position is None:
            state_machines = getattr(engine, "_step4_state_machines", {})
            state_machine = (
                state_machines.get(symbol) if isinstance(state_machines, dict) else None
            )
            position = getattr(state_machine, "current_position", None)
            if position is None:
                account = getattr(engine, "account", None)
                positions = getattr(account, "positions", {})
                position = positions.get(symbol) if isinstance(positions, dict) else None
        position_payload = (
            position.to_dict() if callable(getattr(position, "to_dict", None))
            else position if isinstance(position, dict) else None
        )
        reason_upper = str(reason or "").upper()
        from core.services.exits.hard_stop_service import (
            is_account_or_market_circuit_breaker_reason,
        )
        is_lobster_safety_exit = reason_upper in {
            "EXIT_INITIAL_ATR_HARD_STOP",
            "EXIT_BY_INITIAL_HARD_STOP",
            "HARD_STOP_LOSS",
            "CIRCUIT_BREAKER_HARD_SL",
            "EXIT_BY_LOBSTER_2ATR_CIRCUIT_BREAKER",
            "EXIT_BY_LOBSTER_3ATR_BLACK_SWAN_CIRCUIT_BREAKER",
        } or "CIRCUIT_BREAKER" in reason_upper
        is_emergency_exit = (
            is_account_or_market_circuit_breaker_reason(reason_upper)
            or is_lobster_safety_exit
        )
        from core.services.lobster_5m_policy import (
            LOBSTER_OUTER_PEAK_EXIT_REASON,
            LOBSTER_OUTER_VALLEY_EXIT_REASON,
            LOBSTER_TREND_EXIT_REASONS,
        )
        is_lobster_outer_turn_exit = reason_upper in {
            LOBSTER_OUTER_PEAK_EXIT_REASON,
            LOBSTER_OUTER_VALLEY_EXIT_REASON,
        }
        is_lobster_kc_exit = reason_upper in LOBSTER_TREND_EXIT_REASONS
        if (
            not is_emergency_exit
            and not is_lobster_outer_turn_exit
            and not is_lobster_kc_exit
            and "MANUAL" not in reason_upper
            and "手動" not in str(reason or "")
        ):
            from core.services.exits.entry_candle_exit_lock import (
                is_entry_macro_candle_exit_locked,
            )
            if is_entry_macro_candle_exit_locked(
                position_payload, time.time() * 1000.0,
            ):
                logger.info(
                    "STEP4_5M_ENTRY_BAR_EXIT_LOCK symbol=%s side=%s reason=%s",
                    symbol, held_side, reason,
                )
                return True

        # The 8006 LOBSTER policy has a stricter single exit authority than the
        # shared pivot gate. Revalidate it here as well, so secondary close
        # callers cannot bypass the mapped-midline turn rule.
        from core.services.lobster_5m_policy import lobster_5m_policy_enabled
        if lobster_5m_policy_enabled(symbol):
            reason_upper = str(reason or "").upper()
            if "MANUAL" in reason_upper or "手動" in str(reason or ""):
                return False
            from core.services.lobster_5m_policy import lobster_close_authority_problem
            account = getattr(engine, "account", None)
            attrs = getattr(frame, "attrs", {}) or {}
            frame_5m = attrs.get("df_5m") if isinstance(attrs, dict) else None
            if frame_5m is None:
                cached = getattr(account, "_macro_trend_frame_5m", {}) if account is not None else {}
                frame_5m = cached.get(symbol) if isinstance(cached, dict) else None
            frame_3m = attrs.get("df_3m") if isinstance(attrs, dict) else None
            if frame_3m is None:
                cached = getattr(account, "_macro_trend_frame_3m", {}) if account is not None else {}
                frame_3m = cached.get(symbol) if isinstance(cached, dict) else None
            if current_price is None:
                current_price = (getattr(engine, "tickers", {}) or {}).get(symbol)
            if current_price is None and frame is not None and len(frame):
                current_price = frame.iloc[-1].get("close")
            metadata = (getattr(account, "position_meta", {}) or {}).get(symbol, {})
            close_problem = lobster_close_authority_problem(
                symbol, held_side, reason, frame, frame_5m,
                position=position_payload, current_price=current_price,
                frame_3m=frame_3m,
                metadata=metadata,
            )
            if close_problem:
                logger.info(
                    "LOBSTER_CLOSE_AUTHORITY_VETO symbol=%s held_side=%s requested=%s block=%s",
                    symbol, held_side, reason, close_problem,
                )
            return close_problem is not None
        from core.gates.true_pivot_gate import (
            close_5m_pivot_authority,
            is_urgent_safety_exit_reason,
        )
        if is_urgent_safety_exit_reason(reason):
            return False
        if str(reason or "").upper() in {
            "LOBSTER_PARTIAL_TAKE_PROFIT_50",
            "EXIT_BY_HTF_5M_MIDLINE_REVERSAL",
            "EXIT_BY_HTF_5M_MIDLINE_2BAR_BREAK",
        }:
            return False
        if position is None:
            position = (getattr(engine.account, "positions", {}) or {}).get(symbol)
        if position is None:
            state_machines = getattr(engine, "_step4_state_machines", {})
            state_machine = state_machines.get(symbol) if isinstance(state_machines, dict) else None
            position = getattr(state_machine, "current_position", None)
        if "TRUE_PIVOT_MIDLINE_REVERSAL" in str(reason or "").upper():
            return True
        attrs = getattr(frame, "attrs", {}) if frame is not None else {}
        frame_5m = attrs.get("df_5m") if isinstance(attrs, dict) else None
        from core.services.reverse_entry_cooldown_lock import is_profit_lock_reason
        if is_profit_lock_reason(reason) and str(reason or "").upper() == "EXIT_BY_NET_ROI_STAGED_PROFIT_LOCK":
            from core.services.paper_dual_trend_policy import paper_exit_reason

            quote = (getattr(engine, "tickers", {}) or {}).get(symbol)
            position_payload = (
                position.to_dict() if hasattr(position, "to_dict") else position
            )
            if quote is not None and paper_exit_reason(
                position_payload, frame, quote,
            ) == reason:
                return False
        ok, code, _details = close_5m_pivot_authority(
            frame,
            str(held_side or "").upper(),
            position=position,
            frame_5m=frame_5m,
            frame_15m=attrs.get("df_15m") if isinstance(attrs, dict) else None,
        )
        if not ok:
            logger.warning(
                "POSITION_EXIT_VETO_NOT_5M_TRUE_PIVOT symbol=%s side=%s reason=%s code=%s",
                symbol, held_side, reason, code,
            )
            print(f"🚫 [POSITION_EXIT_VETO_NOT_5M_TRUE_PIVOT] {symbol} {held_side} code={code} reason={reason}", flush=True)
            return True
        return False
    except Exception as exc:
        logger.error("POSITION_EXIT_VETO_5M_GATE_ERROR symbol=%s err=%s", symbol, exc)
        return True  # Fail-Closed


async def _process_wild_swing_symbol(
    engine, symbol, frame, quote, daily_halt, exit_only,
):
    from core.services.candle_data import closed_entry_candles
    from core.services.exits.kc_true_extreme_exit import STATE_KEY as KC_EXIT_STATE_KEY
    from core.gates.breakout_continuation_entry_gate import (
        CONFIRMED_2BAR_BREAKOUT,
        CONTINUATION_OUTSIDE_KC,
        INSTANT_BREAKOUT_INSIDE,
    )
    from core.services.strategies.wild_swing_strategy import WildSwingStrategy

    strategy = getattr(engine, "_wild_swing_strategy", None)
    if strategy is None:
        strategy = engine._wild_swing_strategy = WildSwingStrategy()
    closed = closed_entry_candles(frame)
    if closed.empty or "timestamp" not in closed:
        return [], []

    latest_closed_bar_id = float(closed.iloc[-1]["timestamp"])
    if symbol not in strategy.states:
        strategy.reset_symbol(symbol, latest_closed_bar_id)

    # ══════════════════════════════════════════════════════════════════════
    # 【三層流水線唯一通道】：數據層 -> 裁決層 (ExitGate/EntryGate) -> 執行層 (ExecutionManager)
    # 同步獲取 15M 大週期 K 棒 (frame_15m)，提供宏觀大趨勢判定，徹底杜絕單看 1M 雜訊開錯邊！
    # ══════════════════════════════════════════════════════════════════════
    frame_15m = None
    frame_5m = None
    if hasattr(engine, "fetch_klines"):
        try:
            frame_15m = await engine.fetch_klines(symbol, timeframe="15m", limit=50, keep_live=True)
            if frame_15m is not None and not frame_15m.empty:
                frame_15m = engine.strategy.compute_indicators(frame_15m.copy())
                if hasattr(engine, "account"):
                    if not hasattr(engine.account, "_macro_trend_frame_15m"):
                        engine.account._macro_trend_frame_15m = {}
                    engine.account._macro_trend_frame_15m[symbol] = frame_15m.copy()
                if not hasattr(engine, "_macro_trend_frame_15m"):
                    engine._macro_trend_frame_15m = {}
                engine._macro_trend_frame_15m[symbol] = frame_15m.copy()
        except Exception as e:
            logger.debug(f"[{symbol}] fetch 15m klines exception: {e}")
        try:
            frame_5m = await engine.fetch_klines(symbol, timeframe="5m", limit=50, keep_live=True)
            if frame_5m is not None and not frame_5m.empty:
                frame_5m = engine.strategy.compute_indicators(frame_5m.copy())
        except Exception as e:
            logger.debug(f"[{symbol}] fetch 5m klines exception: {e}")

    # Preserve the exact higher-timeframe snapshots on the 1m decision frame so
    # scan-time gates and final send-time revalidation consume identical data.
    if isinstance(frame, pd.DataFrame):
        if isinstance(frame_5m, pd.DataFrame) and not frame_5m.empty:
            from core.services.mapped_5m_kc import rolling_mapped_5m_kc_midline
            mapped_midline = rolling_mapped_5m_kc_midline(frame, frame_5m)
            if len(mapped_midline) == len(frame):
                frame["mapped_5m_kc_middle"] = mapped_midline
        from core.gates.htf_trend_lock import summarize_htf_frames
        frame.attrs["htf_trend_summary"] = summarize_htf_frames(frame_5m, frame_15m)
        if isinstance(frame_5m, pd.DataFrame) and not frame_5m.empty:
            frame.attrs["df_5m"] = frame_5m
        if isinstance(frame_15m, pd.DataFrame) and not frame_15m.empty:
            frame.attrs["df_15m"] = frame_15m
    if isinstance(frame_5m, pd.DataFrame) and hasattr(engine, "account"):
        cache = getattr(engine.account, "_macro_trend_frame_5m", None)
        if not isinstance(cache, dict):
            cache = engine.account._macro_trend_frame_5m = {}
        cache[symbol] = frame_5m.copy()

    # Cache the 1m exit frame only after the confirmed 5m/15m snapshots have
    # been attached. Tick and execution callbacks read this cached copy; saving
    # it earlier silently dropped the HTF attrs and made valid HTF data appear
    # unavailable to exit gates.
    if not hasattr(engine, "_channel_exit_frames"):
        engine._channel_exit_frames = {}
    engine._channel_exit_frames[symbol] = frame.copy()
    if hasattr(engine, "account"):
        if not hasattr(engine.account, "_channel_exit_frames"):
            engine.account._channel_exit_frames = {}
        engine.account._channel_exit_frames[symbol] = frame.copy()

    from core.paper_account import PaperAccount
    if isinstance(getattr(engine, "account", None), PaperAccount):
        step4_states = getattr(engine, "_step4_state_machines", None)
        if not isinstance(step4_states, dict):
            step4_states = engine._step4_state_machines = {}
        engine.account._step4_state_machines = step4_states
        cross_locks = getattr(engine, "_paper_cross_entry_locks", None)
        if not isinstance(cross_locks, dict):
            cross_locks = engine._paper_cross_entry_locks = {}
        engine.account._paper_cross_entry_locks = cross_locks
        engine._step4_entry_in_progress = getattr(engine, "_step4_entry_in_progress", set())
        engine._step4_close_in_progress = getattr(engine, "_step4_close_in_progress", set())
        engine.account._step4_entry_in_progress = engine._step4_entry_in_progress
        engine.account._step4_close_in_progress = engine._step4_close_in_progress

    from core.services.execution_manager import ExecutionManager
    from core.services.lobster_5m_policy import lobster_5m_policy_enabled
    lobster_state_machine_only = lobster_5m_policy_enabled(symbol)
    position_before = symbol in getattr(engine.account, "positions", {})
    paper_position_before = (
        position_before
        if isinstance(getattr(engine, "account", None), PaperAccount) else False
    )
    wait_authority = getattr(engine, "wait_entry_authority", None)
    if position_before and wait_authority is not None:
        wait_authority.suspend_for_position(symbol)
    held_symbols = set()
    if isinstance(getattr(engine, "account", None), PaperAccount):
        held_symbols = getattr(engine.account, "_kc_midline_hold_this_cycle", None)
        if not isinstance(held_symbols, set):
            held_symbols = engine.account._kc_midline_hold_this_cycle = set()
        held_symbols.discard(symbol)
    if not lobster_state_machine_only:
        await ExecutionManager.process_symbol_pipeline(
            symbol=symbol,
            engine_or_account=engine,
            klines_df=frame,
            quote=quote,
            frame_15m=frame_15m,
            frame_5m=frame_5m,
        )
    else:
        logger.info(
            "LOBSTER_LEGACY_EXECUTION_PIPELINE_DISABLED symbol=%s authority=STEP4_NATIVE_5M_STATE",
            symbol,
        )

    wait_entry_submitted = False
    from core.config import (
        ENTRY_SUBMISSION_ENABLED,
        PAPER_TRADING,
        TRADING_ENABLED,
    )
    from core.testnet_account import BinanceTestnetAccount
    wait_account = getattr(engine, "account", None)
    paper_wait_enabled = (
        PAPER_TRADING
        and ENTRY_SUBMISSION_ENABLED
        and isinstance(wait_account, PaperAccount)
    )
    testnet_wait_enabled = (
        TRADING_ENABLED
        and ENTRY_SUBMISSION_ENABLED
        and isinstance(wait_account, BinanceTestnetAccount)
        and not wait_account._is_live_mainnet()
    )
    if paper_wait_enabled or testnet_wait_enabled:
        wait_entry_submitted = await _run_wait_authorities(
            engine,
            symbol,
            frame,
            quote,
            daily_halt,
            exit_only,
            position_before,
            include_kc2bar=not lobster_state_machine_only,
        )
    if wait_entry_submitted:
        return [], []

    if isinstance(getattr(engine, "account", None), PaperAccount) and symbol in held_symbols:
        held_symbols.discard(symbol)
        logger.info(
            "🛡️ [PAPER_HOLD_CYCLE_COMPLETE] symbol=%s reason=KC_MIDLINE_DIRECTION_UNCHANGED",
            symbol,
        )
        return [], []
    if (paper_position_before
            and isinstance(getattr(engine, "account", None), PaperAccount)
            and symbol not in engine.account.positions):
        logger.info(
            "🛡️ [PAPER_CLOSE_CYCLE_COMPLETE] symbol=%s reason=POSITION_CLOSED_BY_PAPERACCOUNT",
            symbol,
        )
        return [], []

    # ── 【第四步】：新世代 KC+MA+OI 策略與強型別狀態機乾跑觀測管線 ──
    try:
        await _run_step4_dry_run_pipeline(engine, symbol, frame, quote)
    except Exception as exc:
        logger.error(f"[STEP4_DRY_RUN_ERROR] {symbol} error={exc}", exc_info=True)

    # 依使用者重構指示：三層流水線為唯一通道，嚴禁任何舊規則 (WildSwingStrategy / MemePeakHunter) 介入或掉落舊分支偷平倉！
    return [], []

    await _reconcile_wait_claims(engine, symbol)
    position = engine.account.positions.get(symbol)
    entry_frame = frame
    # CAP/Lobster entry decisions must pass the strategy's live quote and
    # structure checks. External WAIT and KC2BAR authorities can otherwise
    # authorize entries without the same width/MA5 and two-bar short filters.
    if position:
        wait_candidate = None
    else:
        boundary_provider = getattr(engine, "_entry_boundary_frame", None)
        if not callable(boundary_provider):
            logger.warning(
                "WAIT_ENTRY_BLOCK symbol=%s reason=FINALITY_PROVIDER_MISSING",
                symbol,
            )
            entry_frame = None
        else:
            try:
                entry_frame = await boundary_provider(symbol)
            except Exception:
                logger.exception(
                    "WAIT_ENTRY_BLOCK symbol=%s reason=FINALITY_REFRESH_FAILED",
                    symbol,
                )
                entry_frame = None
        if (
            entry_frame is None
            or entry_frame.empty
            or not entry_frame.attrs.get("entry_finality_verified")
            or entry_frame.attrs.get("timeframe_ms") not in (60_000, 180_000)
        ):
            logger.warning(
                "WAIT_ENTRY_BLOCK symbol=%s reason=UNVERIFIED_FINALITY_FRAME",
                symbol,
            )
            entry_frame = None
            wait_candidate = None
        else:
            wait_candidate = None
    _dispatch_wait_outbox(engine.wait_entry_authority, symbol)
    if position:
        meta_store = getattr(engine.account, "position_meta", None)
        if not isinstance(meta_store, dict):
            meta_store = {}
            engine.account.position_meta = meta_store
        position_meta = meta_store.setdefault(symbol, {})
        exit_decision = strategy.evaluate_exit(
            symbol,
            position,
            frame,
            quote=quote,
        )
        if exit_decision is None:
            from core.services.strategies.meme_peak_hunter import MemePeakHunterStrategy
            from core.symbol_aliases import is_meme_breakout_symbol
            if is_meme_breakout_symbol(symbol):
                meme_exit = MemePeakHunterStrategy.evaluate_exit(symbol, position, frame, quote)
                if meme_exit is not None:
                    exit_code, exit_reason, exit_details = meme_exit
                    exit_decision = {
                        "side": position.get("side"),
                        "reason": exit_code,
                        "bar_id": frame.iloc[-1].get("timestamp", 0.0) if len(frame) > 0 else 0.0,
                        "kc_exit": exit_details,
                        "entry_mode": position.get("entry_mode", "WILD_SWING"),
                    }
        position_state_changed = False
        for key in ("highest_price", "lowest_price"):
            value = position.get(key)
            if value is None:
                continue
            try:
                price_extreme = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(price_extreme) or price_extreme <= 0:
                continue
            previous_extreme = position_meta.get(key)
            if key == "highest_price":
                updated_extreme = max(float(previous_extreme or 0.0), price_extreme)
            else:
                updated_extreme = min(
                    float(previous_extreme or price_extreme),
                    price_extreme,
                )
            if previous_extreme != updated_extreme:
                position_meta[key] = updated_extreme
                position_state_changed = True
        kc_exit_state = position.get(KC_EXIT_STATE_KEY)
        if (
            isinstance(kc_exit_state, dict)
            and position_meta.get(KC_EXIT_STATE_KEY) != kc_exit_state
        ):
            position_meta[KC_EXIT_STATE_KEY] = copy.deepcopy(kc_exit_state)
            position_state_changed = True
        if position.get("profit_floor_armed") is True:
            if position_meta.get("profit_floor_armed") is not True:
                position_meta["profit_floor_armed"] = True
                position_state_changed = True
        if position_state_changed:
            save_state = getattr(engine.account, "save_state", None)
            if callable(save_state):
                save_state()
            else:
                logger.error(
                    "WILD_SWING_PROFIT_LOCK_PERSISTENCE_BLOCK "
                    "symbol=%s reason=ACCOUNT_SAVE_UNAVAILABLE",
                    symbol,
                )
        if exit_decision is not None:
            side_decision = str(exit_decision.get("side", "")).upper()
            exit_reason_upper = str(exit_decision.get("reason", "")).upper()
            # These exits have their own evidence checks in the unified exit
            # gate and final math gate. Legacy pullback guards must not veto them.
            evidence_exit = any(token in exit_reason_upper for token in (
                "PROFIT_LOCK", "RATCHET", "TRAILING_LOCK", "PROFIT_FLOOR",
                "WATERFALL", "CATASTROPHIC", "ABNORMAL",
                "TRUE_PEAK", "TRUE_VALLEY", "PIVOT",
            ))
            last_bar = frame.iloc[-1].to_dict() if frame is not None and not frame.empty else {}
            kc_bundle = {
                "mid": float(last_bar.get("kc_middle", last_bar.get("kc_basis", 0.0)) or 0.0),
                "upper": float(last_bar.get("kc_upper", 0.0) or 0.0),
                "lower": float(last_bar.get("kc_lower", 0.0) or 0.0),
            }
            ema13_val = float(last_bar.get("ema13", last_bar.get("ma15", 0.0)) or 0.0)
            ema5_val = float(last_bar.get("ema5", last_bar.get("ma5", 0.0)) or 0.0)

            # ── 多單防洗盤硬守衛（Veto Long Exit）：收盤跌破 KC 中軌前，只要中軌向上，強制禁止平多！──
            if side_decision == "LONG" and not evidence_exit:
                from core.services.exits.anti_fakeout_exit_guard import should_veto_long_exit
                veto_needed, veto_reason = should_veto_long_exit(
                    candle=last_bar,
                    kc=kc_bundle,
                    ema13=ema13_val,
                    ema5=ema5_val,
                    position=position,
                    exit_reason=exit_decision.get("reason", ""),
                    details=exit_decision.get("kc_exit") or {},
                    quote=quote,
                    frame=frame,
                )
                if veto_needed:
                    logger.warning(
                        "[多單防洗盤硬守衛 VETO] %s 平多被一票否決！原因: %s | 擬平倉理由: %s | 報價: %s",
                        symbol, veto_reason, exit_decision.get("reason"), quote,
                    )
                    print(
                        f"[多單防洗盤硬守衛 VETO] {symbol} 平多被一票否決！原因: {veto_reason} | 擬平倉理由: {exit_decision.get('reason')} | 報價: {quote}",
                        flush=True,
                    )
                    exit_decision = None

            if side_decision == "LONG" and exit_decision is not None and not evidence_exit:
                from core.services.chart_1m_scalper import is_scalping_1m_pullback_holding
                if is_scalping_1m_pullback_holding(frame, "LONG"):
                    logger.warning(
                        "[1M回踩蓄勢防洗 VETO] %s 價格在慢線之上觸及快線但未破慢線，同趨勢蓄勢保持持倉！擬平倉理由: %s",
                        symbol, exit_decision.get("reason"),
                    )
                    print(
                        f"[1M回踩蓄勢防洗 VETO] {symbol} 價格在慢線(EMA40)之上觸及快線(EMA15)但未破慢線，同趨勢蓄勢保持持倉，禁止平倉！",
                        flush=True,
                    )
                    exit_decision = None

            # ── 空單防洗盤硬守衛（Veto Short Exit）：只要當前 3M 收盤價仍在 13EMA 之下，且 KC 中軌向下傾斜，強制禁止平空！──
            elif side_decision == "SHORT" and not evidence_exit:
                from core.services.exits.anti_fakeout_exit_guard import should_veto_short_exit
                veto_needed, veto_reason = should_veto_short_exit(
                    candle=last_bar,
                    kc=kc_bundle,
                    ema13=ema13_val,
                    ema5=ema5_val,
                    position=position,
                    exit_reason=exit_decision.get("reason", ""),
                    details=exit_decision.get("kc_exit") or {},
                    quote=quote,
                    frame=frame,
                )
                if veto_needed:
                    logger.warning(
                        "[空單防洗盤硬守衛 VETO] %s 平空被一票否決！原因: %s | 擬平倉理由: %s | 報價: %s",
                        symbol, veto_reason, exit_decision.get("reason"), quote,
                    )
                    print(
                        f"[空單防洗盤硬守衛 VETO] {symbol} 平空被一票否決！原因: {veto_reason} | 擬平倉理由: {exit_decision.get('reason')} | 報價: {quote}",
                        flush=True,
                    )
                    exit_decision = None

            if side_decision == "SHORT" and exit_decision is not None and not evidence_exit:
                from core.services.chart_1m_scalper import is_scalping_1m_pullback_holding
                if is_scalping_1m_pullback_holding(frame, "SHORT"):
                    logger.warning(
                        "[1M反彈蓄勢防洗 VETO] %s 價格在慢線之下觸及快線但未破慢線，同趨勢蓄勢保持持倉！擬平倉理由: %s",
                        symbol, exit_decision.get("reason"),
                    )
                    print(
                        f"[1M反彈蓄勢防洗 VETO] {symbol} 價格在慢線(EMA40)之下觸及快線(EMA15)但未破慢線，同趨勢蓄勢保持持倉，禁止平空！",
                        flush=True,
                    )
                    exit_decision = None

        if exit_decision is not None:
            live_bar = frame.iloc[-1].to_dict() if frame is not None and not frame.empty else {}
            logger.warning(
                "POSITION_EXIT_DECISION symbol=%s side=%s reason=%s price=%s "
                "bar_id=%s cause=%s details=%s live_open=%s live_close=%s "
                "live_ma5=%s live_kc_middle=%s entry_mode=%s",
                symbol,
                exit_decision.get("side"),
                exit_decision.get("reason"),
                quote,
                exit_decision.get("bar_id"),
                (exit_decision.get("kc_exit") or {}).get("cause"),
                json.dumps(exit_decision.get("kc_exit") or {}, sort_keys=True),
                live_bar.get("open"),
                quote,
                live_bar.get("ma5"),
                live_bar.get("kc_middle"),
                exit_decision.get("entry_mode"),
            )
            from core.config import TRADING_ENABLED
            if not TRADING_ENABLED:
                logger.info(
                    "🔭 [OBSERVE_SIGNAL_EXIT] symbol=%s side=%s reason=%s quote=%s (TRADING_DISABLED)",
                    symbol,
                    exit_decision.get("side"),
                    exit_decision.get("reason"),
                    quote,
                )
                return [], []

            if _step4_close_pivot_veto(
                engine, symbol, frame,
                "Wild Swing " + exit_decision["reason"], exit_decision.get("side"),
                position=position,
            ):
                return [], []
            closed_ok = await engine.account.close_position(
                symbol,
                quote,
                "Wild Swing " + exit_decision["reason"],
                is_manual=True,
                is_limit=False,
            )
            logger.warning(
                "POSITION_EXIT_RESULT symbol=%s side=%s reason=%s accepted=%s",
                symbol,
                exit_decision.get("side"),
                exit_decision.get("reason"),
                closed_ok,
            )
            if closed_ok and symbol not in engine.account.positions:
                exit_price = getattr(engine.account, "last_closed_price", {}).get(
                    symbol, quote,
                )
                exit_bar_id = exit_decision["bar_id"]
                if frame is not None and not frame.empty:
                    live_bar = frame.iloc[-1]
                    live_bar_id = live_bar.get("timestamp")
                    if (
                        live_bar_id is not None
                        and live_bar.get("is_closed") is not None
                        and not bool(live_bar.get("is_closed"))
                    ):
                        exit_bar_id = float(live_bar_id)
                strategy.record_exit(
                    symbol,
                    exit_decision["side"],
                    exit_price,
                    exit_decision["reason"],
                    exit_bar_id,
                )
            elif exit_decision.get("kc_exit") is not None:
                logger.warning(
                    "WILD_SWING_KC_EXIT_RETRY_PENDING symbol=%s reason=%s",
                    symbol, exit_decision["reason"],
                )
        return [], []

    if exit_only or daily_halt or not math.isfinite(quote) or quote <= 0:
        return [], []
    if (
        symbol in getattr(engine.account, "closing_lock", set())
        or symbol in getattr(engine.account, "pending_limit_orders", {})
    ):
        return [], []

    # ── 趨勢方向單向閥 (Trend Direction One-Way Valve) ──
    # 當市場處於明確趨勢時，鎖死單向，嚴禁逆勢掃描干擾日誌與圖表
    eval_bar = frame.iloc[-1].to_dict() if frame is not None and not frame.empty else {}
    c_ma5 = float(eval_bar.get("ema5", eval_bar.get("ma5", 0.0)) or 0.0)
    c_ma15 = float(eval_bar.get("ema13", eval_bar.get("ma15", 0.0)) or 0.0)
    c_kc_mid = float(eval_bar.get("kc_middle", eval_bar.get("kc_basis", 0.0)) or 0.0)

    # 判斷 KC 中軌趨勢
    kc_mid_slope = 0.0
    if len(frame) >= 2:
        try:
            prev_mid = float(frame.iloc[-2].get("kc_middle", frame.iloc[-2].get("kc_basis", 0.0)) or 0.0)
            if prev_mid > 0 and c_kc_mid > 0:
                kc_mid_slope = (c_kc_mid - prev_mid) / prev_mid
        except Exception:
            pass

    # 1. 單邊空頭主跌格局：KC 中軌向下 (kc_mid_slope < 0) 且均線空頭排列 (EMA5 < EMA13)，或價格在 KC 中軌下方受阻
    if (kc_mid_slope < 0 or (c_ma5 < c_ma15 and quote < c_kc_mid)):
        scan_sides = ("SHORT",)
    # 2. 單邊多頭主升格局：KC 中軌向上 (kc_mid_slope > 0) 且均線多頭排列 (EMA5 > EMA13)，或價格在 KC 中軌上方衝刺
    elif (kc_mid_slope > 0 or (c_ma5 > c_ma15 and quote > c_kc_mid)):
        scan_sides = ("LONG",)
    else:
        scan_sides = ("LONG", "SHORT")

    kc2bar_candidates = []

    # ── 第一優先：EMA5 / EMA13 交叉獨立開倉服務 (能開就開) ──
    from core.services.ema_cross_entry_service import EmaCrossEntryService
    from core.gates.strict_entry_and_immunity_gate import resolve_kc_trend
    active_pos = engine.account.positions.get(symbol)
    htf_trend_val = resolve_kc_trend(frame)
    past_trades = getattr(engine.account, 'trade_records', []) or getattr(engine.account, 'trades', [])

    signals = []
    ema_evaluations = []
    for s_side in ("LONG", "SHORT"):
        e_sig, e_reason = EmaCrossEntryService.evaluate_entry(
            symbol, frame, s_side,
            position=active_pos,
            last_closed_trades=past_trades,
            htf_15m_trend=htf_trend_val,
        )
        ema_evaluations.append(f"{s_side}:{e_reason}")
        if e_sig is not None:
            signals.append(e_sig)

    # Evaluate both authorized entry families independently. Previously an
    # EMA candidate suppressed breakout evaluation entirely, so a later veto
    # of that EMA candidate also discarded a valid second-bar KC breakout.
    from core.services.two_stage_breakout_service import TwoStageBreakoutService
    breakout_signals = []
    for side in scan_sides:
        b_sig = TwoStageBreakoutService.evaluate(
            frame, side,
            symbol=symbol,
            position=active_pos,
            mode="HYBRID",
        )
        if b_sig is not None:
            b_sig["entry_pattern"] = "BREAKOUT"
            b_sig["entry_signal_mode"] = "BREAKOUT"
            b_sig["structure_confirmed"] = True
            b_sig["channel_expanding"] = True
    from core.services.chart_1m_scalper import evaluate_scalping_1m_signal
    for s_side in scan_sides:
        s_ok, s_reason, s_meta = evaluate_scalping_1m_signal(frame, s_side)
        if s_ok:
            bar_ts = float(frame.iloc[-1].get("timestamp", 0.0))
            s_cand = {
                "symbol": symbol,
                "side": s_side,
                "entry_pattern": "BREAKOUT",
                "entry_signal_mode": "BREAKOUT",
                "structure_confirmation": "CONFIRMED_2BAR_BREAKOUT",
                "structure_confirmed": True,
                "channel_expanding": True,
                "reason": s_reason,
                "bar_id": bar_ts,
                "entry_source": "SCALPING_1M_BREAKOUT",
                "entry_price": quote,
                "size_ratio": 1.0,
            }
            breakout_signals.append(s_cand)
    signals.extend(breakout_signals)

    if not signals:
        signals = [
                strategy.evaluate_entry(
                    symbol, frame, side, tick_price=quote,
                )
                for side in scan_sides
            ]
        from core.services.key_level_dip_sniper import KeyLevelDipSniperService
        for side in scan_sides:
            dip_sig = KeyLevelDipSniperService.evaluate_entry(
                symbol, frame, side, tick_price=quote,
            )
            if dip_sig is not None:
                signals.append(dip_sig)
        from core.services.strategies.meme_peak_hunter import MemePeakHunterStrategy
        for side in scan_sides:
            meme_sig = MemePeakHunterStrategy.evaluate_entry(
                symbol, frame, side, tick_price=quote,
            )
            if meme_sig is not None:
                signals.append(meme_sig)

    signals = [signal for signal in signals if signal is not None]
    scan_bar_id = float(closed.iloc[-1].get("timestamp", 0.0))
    last_scan_by_symbol = getattr(engine, "_last_entry_scan_log_bar", None)
    if not isinstance(last_scan_by_symbol, dict):
        last_scan_by_symbol = engine._last_entry_scan_log_bar = {}
    if last_scan_by_symbol.get(symbol) != scan_bar_id:
        last_scan_by_symbol[symbol] = scan_bar_id
        logger.info(
            "ENTRY_SCAN_RESULT symbol=%s timeframe_ms=%s bar=%s ema=%s breakout=%s candidates=%s",
            symbol,
            frame.attrs.get("timeframe_ms"),
            scan_bar_id,
            ",".join(ema_evaluations),
            ",".join(str(item.get("entry_source") or item.get("type") or "BREAKOUT") for item in breakout_signals)
            or "NO_CLOSED_2BAR_SIGNAL",
            ",".join(
                f"{item.get('side')}:{item.get('entry_source') or item.get('structure_confirmation')}"
                for item in signals
            ) or "NONE",
        )
    authorities = []
    if wait_candidate is not None:
        authorities.append({**wait_candidate, "authority": "WAIT"})
    authorities.extend(kc2bar_candidates)
    authorities.extend(
        {"side": signal["side"], "authority": "WILD_SWING", "signal": signal}
        for signal in signals
    )
    authorities, kc_authorized_side = _filter_authorities_by_kc_direction(
        authorities, entry_frame,
    )
    if kc_authorized_side is not None:
        logger.info(
            "ENTRY_AUTHORITY_KC_DIRECTION_FILTER symbol=%s side=%s remaining=%s",
            symbol, kc_authorized_side,
            sorted({item["side"] for item in authorities}),
        )
    wait_authority = getattr(engine, "wait_entry_authority", None)
    if wait_authority is None:
        eligible_signals = [
            item["signal"] for item in authorities
            if item.get("authority") == "WILD_SWING"
        ]
        if len(eligible_signals) != 1:
            return [], []
        arbitration = {
            "status": "ONE_ORDER",
            "winner": {
                "authority": "WILD_SWING",
                "side": eligible_signals[0]["side"],
                "signal": eligible_signals[0],
            },
        }
    else:
        arbitration = wait_authority.arbitrate(authorities)
    if arbitration["status"] == "BLOCKED_OPPOSITE_AUTHORITIES":
        logger.warning(
            "ENTRY_AUTHORITY_ARBITRATION_BLOCK symbol=%s sides=%s",
            symbol, sorted({item["side"] for item in authorities}),
        )
        return [], []
    if arbitration["status"] == "NO_AUTHORITY":
        return [], []

    winner = arbitration["winner"]
    if winner["authority"] == "WAIT":
        await _submit_wait_entry(engine, symbol, entry_frame, wait_candidate)
        _dispatch_wait_outbox(engine.wait_entry_authority, symbol)
        return [], []
    if winner["authority"] == "KC2BAR":
        await _submit_kc2bar_entry(engine, symbol, entry_frame, winner)
        _dispatch_wait_outbox(engine.wait_entry_authority, symbol)
        return [], []

    signal = winner["signal"]
    if signal.get("structure_confirmation") in {"MA_CROSSOVER", "MA5_MA15_1M_CROSS", "CROSSOVER"}:
        from core.gates.ma5_ma15_cross_entry_gate import (
            store_pending_retest_ticket,
            validate_ma5_ma15_cross_entry,
        )
        cross_ok, cross_reason, cross_details = validate_ma5_ma15_cross_entry(
            frame, signal["side"], price=quote, symbol=symbol,
        )
        if not cross_ok and cross_details.get("pending_retest_eligible"):
            account = getattr(engine, "account", None)
            ticket = store_pending_retest_ticket(
                account, symbol, signal["side"], frame, cross_details,
            ) if account is not None else None
            if ticket is not None:
                logger.info(
                    "PENDING_RETEST_CREATED symbol=%s side=%s origin_bar=%s window=%s source=symbol_runner",
                    symbol, signal["side"], ticket.get("origin_cross_bar_id"),
                    ticket.get("window_bars"),
                )
        if not cross_ok:
            log_entry_gate(
                engine, symbol, signal["side"], "GATE", cross_reason,
                float(frame.iloc[-1].get("timestamp", 0.0)),
            )
            logger.info(
                "WILD_SWING_CROSS_TREND_BLOCK symbol=%s side=%s reason=%s",
                symbol, signal["side"], cross_reason,
            )
            return [], []
    if signal.get("structure_confirmation") not in {
        CONFIRMED_2BAR_BREAKOUT,
        INSTANT_BREAKOUT_INSIDE,
        CONTINUATION_OUTSIDE_KC,
        "MA_CROSSOVER",
        "FIVE_LINE_CONTINUATION",
        "INSTANT_BURST_BREAKOUT",
        "MA5_MA15_1M_CROSS",
        "DIP_SNIPER",
        "MEME_PEAK_HUNTER",
        "MID_LINE_BREAKDOWN",
        "MID_LINE_BREAKOUT",
        "BREAKOUT",
        "CONTINUATION",
        "BREAK_STRONG",
        "BREAK_CONFIRM",
        "BREAK_CONFIRM_OPP",
        "BREAK_STRONG_ADD",
        "BREAK_SINGLE",
    }:
        logger.error(
            "WILD_SWING_ENTRY_BLOCK symbol=%s side=%s mode=%s reason=ENTRY_GATE_REQUIRED",
            symbol, signal["side"], signal.get("structure_confirmation"),
        )
        return [], []
    signal_bar_id = float(signal["bar_id"])
    if getattr(engine, "_last_attempt_signal_bars", None) is None:
        engine._last_attempt_signal_bars = {}
    if engine._last_attempt_signal_bars.get(symbol) == signal_bar_id:
        return [], []
    engine._last_attempt_signal_bars[symbol] = signal_bar_id
    if signal.get("is_intrabar") is True:
        live_bar = frame.iloc[-1]
        if (
            bool(live_bar.get("is_closed", True))
            or float(live_bar.get("timestamp", -1)) != signal_bar_id
        ):
            logger.info(
                "WILD_SWING_ENTRY_BLOCK symbol=%s side=%s bar=%s reason=LIVE_CANDLE_IDENTITY_CHANGED",
                symbol, signal["side"], signal_bar_id,
            )
            return [], []
        current_bar = live_bar
    else:
        current_bar = closed.iloc[-1]
    from core.gates.macro_candle_structure_gate import MacroCandleStructureGate

    macro_fields = (
        "open", "high", "low", "close", "kc_upper", "kc_lower",
        "kc_middle", "ma15", "atr",
    )
    missing_macro_fields = [field for field in macro_fields if field not in current_bar]
    if missing_macro_fields:
        macro_allowed = False
        macro_reason = (
            "VETO_INVALID_MARKET_DATA: missing "
            + ",".join(missing_macro_fields)
        )
    else:
        try:
            macro_bar = {
                field: float(current_bar[field])
                for field in ("open", "high", "low", "close")
            }
            macro_indicators = {
                field: float(current_bar[field])
                for field in ("kc_upper", "kc_lower", "kc_middle", "ma15", "atr")
            }
            if len(closed) >= 1:
                prev_bar = closed.iloc[-2] if len(closed) >= 2 else closed.iloc[-1]
                macro_indicators["ma15_previous"] = float(prev_bar.get("ma15", current_bar["ma15"]))
                macro_indicators["kc_middle_previous"] = float(prev_bar.get("kc_middle", current_bar["kc_middle"]))
                macro_indicators["ma5_previous"] = float(prev_bar.get("ma5", current_bar.get("ma5", current_bar["close"])))
            for field in (
                "ma5_current", "ma5_previous",
                "kc_middle_current", "kc_middle_previous",
                "ma15_current", "ma15_previous",
            ):
                if field in signal:
                    macro_indicators[field] = float(signal[field])
        except (TypeError, ValueError, OverflowError):
            macro_allowed = False
            macro_reason = "VETO_INVALID_MARKET_DATA: non-numeric structure"
        else:
            values = tuple(macro_bar.values()) + tuple(macro_indicators.values())
            if (
                not all(math.isfinite(value) for value in values)
                or macro_indicators["atr"] <= 0
                or macro_indicators["kc_upper"] <= macro_indicators["kc_lower"]
            ):
                macro_allowed = False
                macro_reason = "VETO_INVALID_MARKET_DATA: invalid KC/ATR values"
            else:
                macro_allowed, macro_reason = MacroCandleStructureGate().can_open(
                    signal["side"],
                    macro_bar,
                    macro_indicators,
                    symbol=symbol,
                    entry_pattern=signal.get("entry_pattern"),
                    structure_confirmation=signal.get("structure_confirmation"),
                    structure_confirmed=signal.get("structure_confirmed") is True,
                    channel_expanding=signal.get("channel_expanding") is True,
                )
    if not macro_allowed:
        logger.info(
            "【純數學 Gate 拒絕】symbol=%s side=%s pattern=%s bar=%s signal=%s reason=%s",
            symbol, signal["side"], signal["entry_pattern"],
            signal_bar_id, signal["reason"], macro_reason,
        )
        return [], []
    logger.info(
        "【純數學 Gate 通過: %s】symbol=%s side=%s mode=%s bar=%s",
        signal["entry_pattern"], symbol, signal["side"],
        signal["structure_confirmation"], signal_bar_id,
    )

    logger.info(
        "WILD_SWING_FINAL_VISION_GATE_PENDING symbol=%s side=%s confirmation=%s bar=%s",
        symbol, signal["side"], signal["structure_confirmation"], signal_bar_id,
    )
    from core.gates.trend_riding_strategy import can_open_position
    last_trade = getattr(engine.account, 'last_closed_trades', {}).get(symbol, {})
    last_closed_p = float(last_trade.get('price') or 0.0) if isinstance(last_trade, dict) else 0.0
    gate_ok, gate_reason, _ = can_open_position(
        # Keep the live candle for an intrabar WILD_SWING candidate. The gate
        # re-derives the same pattern against the current quote before submit.
        df=frame,
        side=signal["side"],
        quote=quote,
        symbol=symbol,
        last_closed_side=getattr(engine.account, 'last_closed_side', {}).get(symbol, ''),
        last_closed_ts=getattr(engine.account, 'last_closed_at', {}).get(symbol, 0.0),
        last_closed_price=last_closed_p,
        entry_confirmation=signal.get("structure_confirmation"),
    )
    if not gate_ok:
        log_entry_gate(engine, symbol, signal['side'], 'GATE', gate_reason, float(frame.iloc[-1].get('timestamp', 0)))
        logger.warning(f"[{symbol}] CRITICAL_BLOCK: Gatekeeper rejected {signal['side']}: {gate_reason}")
        print(f"[{symbol}] [進場攔截 VETO] 防禦門禁一票否決: {gate_reason}", flush=True)
        return [], []

    from core.config import TRADING_ENABLED
    if not TRADING_ENABLED:
        logger.info(
            "🔭 [OBSERVE_SIGNAL_ENTRY] symbol=%s side=%s pattern=%s reason=%s quote=%s (TRADING_DISABLED)",
            symbol,
            signal["side"],
            signal.get("entry_pattern"),
            signal.get("reason"),
            quote,
        )
        return [], []

    # ── EMA 交叉先平再反手機制 (Rule 1) ──
    if signal.get("needs_flip") is True and symbol in engine.account.positions:
        cur_pos = engine.account.positions.get(symbol, {})
        cur_side = cur_pos.get("side", "")
        logger.warning(
            "EMA_CROSS_FLIP: 持有反向倉位 %s %s，執行先平倉再反手開 %s",
            symbol, cur_side, signal["side"]
        )
        if _step4_close_pivot_veto(
            engine, symbol, frame,
            f"EMA_CROSS_FLIP_EXIT_{cur_side}_TO_{signal['side']}", cur_side,
            position=cur_pos,
        ):
            return [], []
        closed_ok = await engine.account.close_position(
            symbol,
            quote,
            f"EMA_CROSS_FLIP_EXIT_{cur_side}_TO_{signal['side']}",
            is_manual=True,
            is_limit=False,
        )
        if not closed_ok or symbol in engine.account.positions:
            logger.error("EMA_CROSS_FLIP: 平倉現有反向部位失敗，取消反手開倉")
            return [], []

    opened = await engine.execute_dual_tf_entry(
        symbol=symbol,
        frame=frame,
        price=quote,
        side=signal["side"],
        mode_name=f"WILD_SWING_{signal['reason']}",
        meta_dict=signal,
        entry_mode="WILD_SWING",
    )
    logger.info(
        "【執行下單】symbol=%s side=%s pattern=%s bar=%s result=%s",
        symbol, signal["side"], signal["entry_pattern"],
        signal_bar_id, "FILLED" if opened else "REJECTED",
    )
    if opened and symbol in engine.account.positions:
        strategy.record_entry_fill(symbol, signal["bar_id"])
    return [], []


def _verify_runner_1m_entry_finality(frame: Any) -> bool:
    """Verify closed-bar continuity and an active forming 1m candle before marking finality."""
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return False
    attrs = getattr(frame, "attrs", None)
    if not isinstance(attrs, dict):
        return False
    if "entry_finality_verified" in attrs:
        return attrs.get("entry_finality_verified") is True

    try:
        interval = float(attrs.get("timeframe_ms") or 0.0)
        snapshot_ms = float(attrs.get("snapshot_ms") or 0.0)
    except (TypeError, ValueError, OverflowError):
        attrs["entry_finality_verified"] = False
        return False
    if 1e8 < snapshot_ms < 1e11:
        snapshot_ms *= 1000.0
    age_ms = time.time() * 1000.0 - snapshot_ms
    required_cols = {"timestamp", "is_closed", "open", "high", "low", "close"}
    if (
        interval != 60_000.0
        or not math.isfinite(snapshot_ms)
        or snapshot_ms <= 0
        or not -5_000.0 <= age_ms <= 180_000.0
        or not required_cols.issubset(frame.columns)
    ):
        attrs["entry_finality_verified"] = False
        return False

    from core.services.candle_data import closed_entry_candles

    closed = closed_entry_candles(frame)
    if len(closed) < 20:
        attrs["entry_finality_verified"] = False
        return False

    live_rows = frame.loc[frame["is_closed"].eq(False)]
    if len(live_rows) != 1 or live_rows.index[-1] != frame.index[-1]:
        attrs["entry_finality_verified"] = False
        return False

    try:
        live_ts = float(frame.iloc[-1]["timestamp"])
        closed_ts = float(closed.iloc[-1]["timestamp"])
        if 1e8 < live_ts < 1e11:
            live_ts *= 1000.0
        if 1e8 < closed_ts < 1e11:
            closed_ts *= 1000.0
    except (KeyError, TypeError, ValueError, OverflowError):
        attrs["entry_finality_verified"] = False
        return False

    if (
        not math.isfinite(live_ts)
        or not math.isfinite(closed_ts)
        or live_ts != closed_ts + 60_000.0
        or not live_ts <= snapshot_ms < live_ts + 60_000.0
    ):
        attrs["entry_finality_verified"] = False
        return False

    attrs["entry_finality_verified"] = True
    return True


async def process_single_symbol_runner(engine, symbol, now_time, btc_1m_turn, daily_halt,
                                       exit_frame=None, exit_quote=None, exit_only=False):
    # 1. 狀態與交易所同步（防重啟失步）
    position = engine.account.positions.get(symbol)
    if position:
        side = position.get("side")
        entry_price = float(position.get("entry_price", 0.0))
        max_profit = float(position.get("max_pnl_usdt", 0.0))
        if side == "LONG":
            strict_strategy.set_state(symbol, PositionState.LONG, {"entry_price": entry_price, "max_pnl": max_profit})
        elif side == "SHORT":
            strict_strategy.set_state(symbol, PositionState.SHORT, {"entry_price": entry_price, "max_pnl": max_profit})
    else:
        strict_strategy.set_state(symbol, PositionState.IDLE)

    # 2. 獲取 5M 操作級別 K 棒
    frame = exit_frame
    if frame is None:
        from core.symbol_aliases import is_meme_breakout_symbol
        timeframe = "1m" if is_meme_breakout_symbol(symbol) else "5m"
        frame = await engine.fetch_klines(symbol, timeframe=timeframe, limit=150, keep_live=True)
        if frame is not None and not frame.empty:
            frame = engine.strategy.compute_indicators(frame.copy())

    if frame is None or frame.empty:
        return [], []

    from core.symbol_aliases import is_meme_breakout_symbol
    wild_swing_symbol = is_meme_breakout_symbol(symbol)
    if wild_swing_symbol:
        timeframe_ms = frame.attrs.get("timeframe_ms")
        if timeframe_ms is None or float(timeframe_ms) != 60_000.0:
            frame = await engine.fetch_klines(
                symbol, timeframe="1m", limit=150, keep_live=True,
            )
            if frame is None or frame.empty:
                return [], []
            frame = engine.strategy.compute_indicators(frame.copy())
            if float(frame.attrs.get("timeframe_ms", 0) or 0) != 60_000.0:
                return [], []
        _verify_runner_1m_entry_finality(frame)
        quote = float(
            exit_quote
            if exit_quote is not None
            else (
                getattr(engine, "tickers", {}).get(symbol)
                or getattr(engine, "tickers", {}).get(to_binance_usdm_symbol(symbol))
                or frame.iloc[-1]["close"]
            )
        )
        if not math.isfinite(quote) or quote <= 0:
            return [], []
        if daily_halt and symbol not in engine.account.positions:
            return [], []
        return await _process_wild_swing_symbol(
            engine, symbol, frame, quote, daily_halt, exit_only,
        )

    if not hasattr(engine, '_channel_exit_frames'):
        engine._channel_exit_frames = {}
    engine._channel_exit_frames[symbol] = frame.copy()
    if hasattr(engine, 'account'):
        if not hasattr(engine.account, '_channel_exit_frames'):
            engine.account._channel_exit_frames = {}
        engine.account._channel_exit_frames[symbol] = frame.copy()

    quote = float(exit_quote if exit_quote is not None else
                  (getattr(engine, 'tickers', {}).get(symbol) or frame.iloc[-1]['close']))
    if not math.isfinite(quote) or quote <= 0:
        return [], []
    if position:
        from core.services.exits.abnormal_candle_exit import two_closed_adverse_abnormal_evidence
        abnormal_evidence = two_closed_adverse_abnormal_evidence(position, frame)
        if abnormal_evidence is not None:
            close_reason = "EXIT_BY_TWO_CLOSED_ADVERSE_ABNORMAL"
            from core.services.exits.authorized_position_exit import automated_position_exit_allowed
            if automated_position_exit_allowed(
                symbol, position, getattr(engine.account, "position_meta", {}).get(symbol, {}),
                close_reason, quote, is_manual=True, frame=frame,
            ):
                closed = await engine.account.close_position(
                    symbol, quote, close_reason, is_manual=True, is_limit=False,
                )
                if closed and symbol not in engine.account.positions:
                    strict_strategy.set_state(symbol, PositionState.IDLE)
                return [], []

    # 3. 獲取 15M 大趨勢級別 K 棒
    frame_15m = None
    try:
        frame_15m = await engine.fetch_klines(symbol, timeframe='15m', limit=80, keep_live=True)
        if frame_15m is not None and not frame_15m.empty:
            frame_15m = engine.strategy.compute_indicators(frame_15m.copy())
    except Exception:
        pass

    c_5m = float(frame.iloc[-1]['close']) if frame is not None and not frame.empty else None
    len_5m = len(frame) if frame is not None else 0
    len_15m = len(frame_15m) if frame_15m is not None else 0

    if not math.isfinite(quote) or quote <= 0:
        return [], []

    if daily_halt and not position:
        logger.error(f"[{symbol}] [RUNNER_PROBE] 5M_Close: {quote} | 15M_Trend: None | Action: REJECT | RejectReason: DAILY_HALT")
        print(f"[{symbol}] [RUNNER_PROBE] 5M_Close: {quote} | 15M_Trend: None | Action: REJECT | RejectReason: DAILY_HALT", flush=True)
        return [], []

    from core.indicators.dual_timeframe_provider import DualTimeframeProvider
    trend_15m_dict = DualTimeframeProvider.get_15m_trend(frame_15m) if frame_15m is not None else {}
    trend_15m = trend_15m_dict.get('15m_big_trend', 'UNKNOWN')

    if position:
        probe_msg = (
            f"[{symbol}] [RUNNER_PROBE] len_5M: {len_5m} | len_15M: {len_15m} | "
            f"5M_Close: {c_5m} | 15M_Trend: {trend_15m} | Pos: {position.get('side')} | "
            f"Action: HOLD | RejectReason: ALREADY_IN_POSITION"
        )
        logger.error(probe_msg)
        print(probe_msg, flush=True)

    # 4. 更新持倉 PnL 與峰值
    unrealized_pnl = 0.0
    if position:
        entry_price = float(position.get("entry_price", 0.0))
        amount = float(position.get("amount", 0.0))
        if position.get("side") == "LONG":
            unrealized_pnl = (quote - entry_price) * amount
        elif position.get("side") == "SHORT":
            unrealized_pnl = (entry_price - quote) * amount

        position["unrealized_pnl"] = unrealized_pnl
        if unrealized_pnl > position.get("max_pnl_usdt", 0.0):
            position["max_pnl_usdt"] = unrealized_pnl

    # ══════════════════════════════════════════════════════════════════════
    # 【情況 A：當前「無持倉」 (IDLE) - 5M+15M 跨週期共振開倉】
    # ══════════════════════════════════════════════════════════════════════
    if not position:
        if exit_only:
            return [], []

        # ──【平倉冷卻期與二次進場回抽追蹤】──
        curr_ts = time.time() * 1000.0
        last_closed_ts = 0.0
        last_closed_action = ""
        last_closed_price = 0.0

        last_closed_raw = getattr(engine.account, 'last_closed_at', {}).get(symbol)
        if last_closed_raw:
            last_closed_ts = float(last_closed_raw) * 1000.0 if float(last_closed_raw) < 1e11 else float(last_closed_raw)
        last_closed_side_raw = getattr(engine.account, 'last_closed_side', {}).get(symbol)
        if last_closed_side_raw:
            last_closed_action = f"CLOSE_{last_closed_side_raw}"
        last_closed_price_raw = getattr(engine.account, 'last_closed_price', {}).get(symbol)
        if last_closed_price_raw:
            last_closed_price = float(last_closed_price_raw)

        for tr in getattr(engine.account, 'trades', []):
            if tr.get('symbol') == symbol and str(tr.get('action', '')).startswith('CLOSE_'):
                tr_ts = float(tr.get('timestamp') or tr.get('id') or 0.0)
                if tr_ts > 0:
                    if tr_ts < 1e11:
                        tr_ts *= 1000.0
                    if tr_ts > last_closed_ts or last_closed_ts == 0.0:
                        last_closed_ts = tr_ts
                        last_closed_action = str(tr.get('action', ''))
                        last_closed_price = float(tr.get('price', 0.0))

        # ──【平倉冷卻期：強制等待 5 根 1M K 棒 (300 秒 = 300,000 ms)】──
        # 徹底避免在同一個底部/頂部連續被巴
        COOLDOWN_MS = 300_000.0  # 強制等待 5 根 1M K 棒 (300 秒)
        is_in_cooldown = (last_closed_ts > 0) and ((curr_ts - last_closed_ts) < COOLDOWN_MS)

        # 分別評估做多與做空潛力
        from core.services.entry_contract import evaluate_entry_contract
        from core.services.candle_data import log_entry_gate

        # 先以 5M+15M 跨週期共振閘門審查
        from core.gates.strict_entry_and_immunity_gate import resolve_kc_trend
        from core.indicators.dual_timeframe_provider import DualTimeframeProvider
        kc_trend_5m = resolve_kc_trend(frame)
        trend_15m_dict = DualTimeframeProvider.get_15m_trend(frame_15m) if frame_15m is not None else {}
        trend_15m = trend_15m_dict.get('15m_big_trend', 'UNKNOWN')

        for candidate_side in ('LONG', 'SHORT'):
            can_enter, gate_reason, meta_dict = MemeSharedProtectionGate.evaluate_entry(
                df_5m=frame, df_15m=frame_15m, quote=quote, side=candidate_side, symbol=symbol,
                last_closed_action=last_closed_action,
                last_closed_price=last_closed_price,
                last_closed_ts=last_closed_ts,
                curr_ts=curr_ts,
            )
            action = 'ENTER' if can_enter else 'REJECT'
            probe_msg = (
                f"[{symbol}] [RUNNER_PROBE] len_5M: {len_5m} | len_15M: {len_15m} | "
                f"5M_Close: {c_5m} | 15M_Trend: {trend_15m} | Side: {candidate_side} | "
                f"Action: {action} | RejectReason: {gate_reason}"
            )
            logger.error(probe_msg)
            print(probe_msg, flush=True)
            if can_enter:
                mode_name = (meta_dict or {}).get('mode', 'MODE_DUAL_TF')
                # ──【平倉後冷卻期硬檢核 (Cooldown Hard Gate)】──
                # 使用者鐵律：「剛觸發平空/平多離場後，強制等待 5 根 1M K 棒 (300秒)，嚴禁同向連續開倉」！
                is_same_side_cooldown = (
                    (candidate_side == 'SHORT' and last_closed_action in ('CLOSE_SHORT', 'EXIT_SHORT')) or
                    (candidate_side == 'LONG' and last_closed_action in ('CLOSE_LONG', 'EXIT_LONG'))
                )
                if is_in_cooldown and is_same_side_cooldown:
                    remaining_s = (COOLDOWN_MS - (curr_ts - last_closed_ts)) / 1000.0
                    cooldown_msg = f"[{symbol}] [冷卻攔截 VETO] 平倉後強制冷卻 5 根 K 棒中，剩餘 {remaining_s:.1f} 秒，禁止開 {candidate_side} ({mode_name})"
                    logger.info(cooldown_msg)
                    print(cooldown_msg, flush=True)
                    continue

                # 最終下單入口二度方向與 MA5 硬鎖檢核
                m5_metrics = DualTimeframeProvider.get_5m_metrics(frame)
                ma5_s = m5_metrics.get('5m_ma5_slope', 0.0)
                ma5_v = m5_metrics.get('5m_ma5', 0.0)
                kc_mid = m5_metrics.get('5m_kc_middle', 0.0)
                # 均線間距 (>= 0.20 ATR) 與 MA5 斜率動能 (>= 0.05 / <= -0.05 ATR) 終極過濾 (Mode 3 斷頭鍘刀已放寬)
                if mode_name != 'MODE3_GUILLOTINE_CUT':
                    ma_ok, ma_reason = MemeSharedProtectionGate.validate_ma_condition(
                        frame, candidate_side, min_gap_atr=0.20, min_down_slope_atr=-0.05, min_up_slope_atr=0.05
                    )
                    if not ma_ok:
                        logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked {candidate_side} due to {ma_reason}")
                        continue

                # 平倉後回抽二次進場終極過濾 (Post-Exit Pullback Re-entry Filter)
                pb_ok, pb_reason = MemeSharedProtectionGate.validate_pullback_reentry(
                    df=frame,
                    side=candidate_side,
                    quote=quote,
                    last_closed_action=last_closed_action,
                    last_closed_price=last_closed_price,
                    last_closed_ts=last_closed_ts,
                    curr_ts=curr_ts,
                    atr=m5_metrics.get('5m_atr', 0.0),
                    ma5=ma5_v,
                )
                if not pb_ok:
                    logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked {candidate_side} due to {pb_reason}")
                    continue

                # 終極「漲勢末端/跌勢末端」與「獲利空間」硬阻斷 (Final Exhaustion & Profit Room VETO)
                strong_bullish_trend = bool((meta_dict or {}).get('strong_bullish_trend', False))
                strong_bearish_trend = bool((meta_dict or {}).get('strong_bearish_trend', False))
                bullish_continuation = bool((meta_dict or {}).get('is_bullish_pullback_continuation', False))
                bearish_continuation = bool((meta_dict or {}).get('is_bearish_pullback_continuation', False))
                exh_ok, exh_reason = MemeSharedProtectionGate.validate_trend_exhaustion(
                    frame,
                    candidate_side,
                    quote,
                    strong_bullish_trend=strong_bullish_trend,
                    strong_bearish_trend=strong_bearish_trend,
                    bullish_continuation=bullish_continuation,
                    bearish_continuation=bearish_continuation,
                )
                if not exh_ok:
                    log_entry_gate(engine, symbol, candidate_side, 'GATE', exh_reason, float(frame.iloc[-1].get('timestamp', 0)))
                    logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked {candidate_side} due to {exh_reason}")
                    print(f"[{symbol}] [進場攔截 VETO] {exh_reason}", flush=True)
                    continue

                room_ok, room_reason = MemeSharedProtectionGate.validate_profit_room(
                    frame,
                    candidate_side,
                    quote,
                    entry_confirmation=mode_name,
                    is_bearish_continuation=bearish_continuation,
                    is_bullish_continuation=bullish_continuation,
                )
                if not room_ok:
                    log_entry_gate(engine, symbol, candidate_side, 'GATE', room_reason, float(frame.iloc[-1].get('timestamp', 0)))
                    logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked {candidate_side} due to {room_reason}")
                    print(f"[{symbol}] [進場攔截 VETO] {room_reason}", flush=True)
                    continue

                if candidate_side == 'LONG':
                    price_ok = (quote >= ma5_v and quote >= kc_mid) if mode_name != 'MODE3_GUILLOTINE_CUT' else (quote >= min(ma5_v, kc_mid))
                    is_ma5_long_ok = (ma5_s > 0) or (price_ok and (ma5_s >= -1e-4 or quote > ma5_v))
                    if not is_ma5_long_ok or not price_ok:
                        ma5_block_msg = f"MA5_SLOPE_NOT_POSITIVE_{ma5_s}" if not is_ma5_long_ok else "PRICE_BELOW_MA5_OR_MID"
                        log_entry_gate(engine, symbol, candidate_side, 'GATE', ma5_block_msg, float(frame.iloc[-1].get('timestamp', 0)))
                        logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked LONG due to non-positive MA5 slope ({ma5_s}) or price < MA5/Middle (quote={quote}, ma5={ma5_v}, mid={kc_mid})")
                        continue
                if candidate_side == 'SHORT':
                    price_ok = (quote <= ma5_v and quote <= kc_mid) if mode_name != 'MODE3_GUILLOTINE_CUT' else (quote <= max(ma5_v, kc_mid))
                    is_ma5_short_ok = (ma5_s < 0) or (price_ok and (ma5_s <= 1e-4 or quote < ma5_v))
                    if not is_ma5_short_ok or not price_ok:
                        ma5_block_msg = f"MA5_SLOPE_NOT_NEGATIVE_{ma5_s}" if not is_ma5_short_ok else "PRICE_ABOVE_MA5_OR_MID"
                        log_entry_gate(engine, symbol, candidate_side, 'GATE', ma5_block_msg, float(frame.iloc[-1].get('timestamp', 0)))
                        logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked SHORT due to non-negative MA5 slope ({ma5_s}) or price > MA5/Middle (quote={quote}, ma5={ma5_v}, mid={kc_mid})")
                        continue

                # 終極「高低位追單、負乖離過大與針尖力竭」雙重把關 (Final Anti-Chase & Pinbar VETO)
                from core.gates.high_position_chase_and_defense_filter import HighPositionChaseAndDefenseFilter
                final_chase_filter = HighPositionChaseAndDefenseFilter()
                fc_ok, fc_reason, _ = final_chase_filter.validate_entry(
                    side=candidate_side,
                    df=frame,
                    quote=quote,
                    last_closed_action=last_closed_action,
                    last_closed_ts=last_closed_ts,
                    last_closed_price=last_closed_price,
                    timeframe_ms=60_000.0,
                    strong_trend=(
                        strong_bullish_trend if candidate_side == 'LONG'
                        else strong_bearish_trend
                    ),
                    bypass_extension_check=(
                        bullish_continuation if candidate_side == 'LONG'
                        else bearish_continuation
                    ),
                )
                if not fc_ok:
                    log_entry_gate(engine, symbol, candidate_side, 'GATE', fc_reason, float(frame.iloc[-1].get('timestamp', 0)))
                    logger.warning(f"[{symbol}] CRITICAL_BLOCK: Final check blocked {candidate_side} due to {fc_reason}")
                    print(f"[{symbol}] [進場攔截 VETO] {fc_reason}", flush=True)
                    continue

                # ──【全域開倉防禦門禁 (一票否決制 Guard Clauses)】──
                from core.services.strategies.defensive_trend_strategy import (
                    check_long_entry,
                    check_short_entry,
                )
                if candidate_side == 'LONG':
                    entry_ok, entry_reason, _ = check_long_entry(frame, symbol=symbol)
                else:
                    entry_ok, entry_reason, _ = check_short_entry(frame, symbol=symbol)

                if not entry_ok:
                    log_entry_gate(engine, symbol, candidate_side, 'GATE', entry_reason, float(frame.iloc[-1].get('timestamp', 0)))
                    logger.warning(f"[{symbol}] CRITICAL_BLOCK: Defensive Entry Gate rejected {candidate_side} due to {entry_reason}")
                    print(f"[{symbol}] [進場攔截 VETO] 防禦門禁一票否決: {entry_reason}", flush=True)
                    continue

                auth_log = (f"[5M_15M_DUAL_TF_AUTHORIZED] Symbol: {symbol} | "
                            f"Mode: {mode_name} | Side: {candidate_side} | Price: {quote}")
                logger.info(auth_log)
                print(auth_log, flush=True)

                # 實盤下單直通（Force Direct Order Execution）
                opened = await engine.execute_dual_tf_entry(
                    symbol=symbol,
                    frame=frame,
                    price=quote,
                    side=candidate_side,
                    mode_name=mode_name,
                    meta_dict=meta_dict,
                )
                if opened and hasattr(engine.account, 'last_closed_at'):
                    if isinstance(engine.account.last_closed_at, dict):
                        engine.account.last_closed_at.pop(symbol, None)
                if opened:
                    from core.gates.ratchet_net_profit_gate import get_ratchet_manager
                    get_ratchet_manager(symbol).reset()
                return [], []
            else:
                if gate_reason and "INSUFFICIENT" not in gate_reason:
                    logger.info(f"[{symbol}] 5M+15M Gate rejected {candidate_side}: {gate_reason}")


        return [], []

    # ══════════════════════════════════════════════════════════════════════
    # 【情況 B：當前「有持倉」 (IN_LONG / IN_SHORT) - 5M+15M 持倉護航與兩道出場】
    # ══════════════════════════════════════════════════════════════════════
    can_exit, exit_reason, exit_details = TrendHoldingAndExitManager.evaluate_exit(
        position=position, df_5m=frame, df_15m=frame_15m, quote=quote, candidate_reason=None,
    )

    if can_exit:
        exit_log = f"[DUAL_TF_EXIT_TRIGGERED] Symbol: {symbol} | Reason: {exit_reason} | Price: {quote}"
        logger.info(exit_log)
        print(exit_log, flush=True)
        is_limit = bool((exit_details or {}).get('is_limit', False))
        limit_price = (exit_details or {}).get('limit_price', quote)
        close_reason = f"DualTF {exit_reason}"
        from core.gates.holding_protection_gate import is_safety_exit_reason
        from core.services.candle_data import kc_midline_exit_hold_evidence
        if not is_safety_exit_reason(close_reason):
            kc_hold = kc_midline_exit_hold_evidence(
                frame, str(position.get("side") or ""),
            )
            if kc_hold["hold"]:
                logger.info(
                    "POSITION_EXIT_VETO_KC_HOLD symbol=%s side=%s "
                    "reason=%s evidence=%s",
                    symbol, position.get("side"), exit_reason, kc_hold,
                )
                return [], []
        from core.services.exits.authorized_position_exit import automated_position_exit_allowed
        if not automated_position_exit_allowed(
            symbol, position, engine.account.position_meta.get(symbol, {}),
            close_reason, quote, is_manual=True,
        ):
            logger.warning(
                "POSITION_EXIT_BLOCK symbol=%s side=%s reason=%s authority=STRICT_SHORT_EXIT_GATE",
                symbol, position.get("side"), exit_reason,
            )
            return [], []
        if _step4_close_pivot_veto(
            engine, symbol, frame, close_reason, position.get("side"),
            position=position,
        ):
            return [], []
        # 即時重置持倉狀態機，原子清除部位與標記
        closed_ok = await engine.account.close_position(
            symbol,
            quote,
            close_reason,
            is_manual=True,
            is_limit=is_limit,
            limit_price=limit_price,
        )
        if not closed_ok:
            logger.warning(
                "POSITION_EXIT_RESULT symbol=%s side=%s reason=%s accepted=false",
                symbol, position.get("side"), exit_reason,
            )
            return [], []
        engine.account.positions.pop(symbol, None)
        if hasattr(engine.account, 'position_meta'):
            engine.account.position_meta.pop(symbol, None)
        strict_strategy.set_state(symbol, PositionState.IDLE)
        if hasattr(engine.account, 'last_closed_at'):
            if isinstance(engine.account.last_closed_at, dict):
                engine.account.last_closed_at[symbol] = time.time()
        from core.gates.ratchet_net_profit_gate import get_ratchet_manager
        get_ratchet_manager(symbol).reset()
        return [], []

    return [], []
