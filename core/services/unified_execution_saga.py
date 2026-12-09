"""Unified Execution Saga, SQLite CAS state store, and startup 3-way reconciliation.

Provides:
- SQLite CAS (Compare-And-Swap) revision control for per-symbol execution state.
- Persistent transaction & atomic flip saga stages:
  FLIP_PREPARED -> CLOSE_SUBMITTED -> CLOSE_CONFIRMED -> OPEN_SUBMITTED -> FLIP_COMPLETED / MANUAL_REVIEW.
- Idempotent startup 3-way reconciliation across PaperAccount, PositionStateMachine,
  PaperAccountTracker, and SQLite pending/UNKNOWN transactions.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_TRADING_DB_PATH = str(Path(__file__).resolve().parents[2] / "data" / "trading.db")

SAGA_ACTIVE_STAGES = frozenset({
    "CLOSE_CLAIMED",
    "FLIP_PREPARED",
    "CLOSE_SUBMITTED",
    "CLOSE_CONFIRMED",
    "OPEN_SUBMITTED",
    "OPEN_SUBMITTED_UNKNOWN",
    "CLOSE_SUBMITTED_UNKNOWN",
    "UNKNOWN",
})

SAGA_TERMINAL_STAGES = frozenset({
    "FLIP_COMPLETED",
    "COMPLETED",
    "FAILED",
    "CLOSE_ONLY_FLAT",
    "MANUAL_REVIEW",
    "TERMINAL_VOID",
})


def _now_ms() -> int:
    return int(time.time() * 1000)


def _canonical_symbol(symbol: str) -> str:
    try:
        from core.symbol_aliases import to_canonical_display_symbol
        return to_canonical_display_symbol(symbol)
    except Exception:
        return str(symbol or "").strip().upper()


class SQLiteCASConflictError(RuntimeError):
    """Raised when a SQLite CAS revision check fails due to concurrent update."""


def close_transaction_client_order_id(transaction_id: str) -> str:
    """Derive a restart-stable client ID from a durable close claim."""
    if not isinstance(transaction_id, str) or not re.fullmatch(r"close-[0-9a-f]{64}", transaction_id):
        raise ValueError("Invalid close transaction ID")
    return f"c-{transaction_id[6:40]}"


class SQLiteExecutionStore:
    """Durable SQLite CAS & transaction saga store backed by data/trading.db."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = os.path.abspath(db_path or os.getenv("TRADING_DB_PATH") or DEFAULT_TRADING_DB_PATH)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_state_cas (
                    symbol TEXT PRIMARY KEY,
                    position_uid TEXT,
                    side TEXT,
                    status TEXT NOT NULL DEFAULT 'NONE',
                    revision INTEGER NOT NULL DEFAULT 0,
                    manual_review INTEGER NOT NULL DEFAULT 0,
                    reconciliation_required INTEGER NOT NULL DEFAULT 0,
                    manual_review_reason TEXT DEFAULT '',
                    wave_id TEXT DEFAULT '',
                    wave_direction TEXT DEFAULT '',
                    wave_started_at INTEGER DEFAULT 0,
                    re_entry_count_in_wave INTEGER NOT NULL DEFAULT 0,
                    last_exit_reason TEXT DEFAULT '',
                    last_exit_candle_ts INTEGER DEFAULT 0,
                    updated_at_ms INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS execution_transactions (
                    transaction_id TEXT PRIMARY KEY,
                    flip_transaction_id TEXT DEFAULT '',
                    symbol TEXT NOT NULL,
                    position_uid TEXT DEFAULT '',
                    action TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    orig_side TEXT DEFAULT '',
                    new_side TEXT DEFAULT '',
                    requested_qty REAL DEFAULT 0.0,
                    filled_qty REAL DEFAULT 0.0,
                    remaining_qty REAL DEFAULT 0.0,
                    avg_price REAL DEFAULT 0.0,
                    result_json TEXT DEFAULT '{}',
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at_ms INTEGER NOT NULL,
                    updated_at_ms INTEGER NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_exec_tx_symbol_stage
                ON execution_transactions(symbol, stage)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_exec_tx_flip
                ON execution_transactions(flip_transaction_id)
            """)

    def get_cas_state(self, symbol: str) -> Dict[str, Any]:
        canon = _canonical_symbol(symbol)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_state_cas WHERE symbol = ?", (canon,),
            ).fetchone()
            if row is not None:
                return dict(row)
            now_ms = _now_ms()
            conn.execute(
                """
                INSERT OR IGNORE INTO execution_state_cas (
                    symbol, position_uid, side, status, revision,
                    manual_review, reconciliation_required, manual_review_reason,
                    updated_at_ms
                ) VALUES (?, '', '', 'NONE', 0, 0, 0, '', ?)
                """,
                (canon, now_ms),
            )
            row = conn.execute(
                "SELECT * FROM execution_state_cas WHERE symbol = ?", (canon,),
            ).fetchone()
            return dict(row) if row is not None else {
                "symbol": canon, "position_uid": "", "side": "", "status": "NONE",
                "revision": 0, "manual_review": 0, "reconciliation_required": 0,
                "manual_review_reason": "", "updated_at_ms": now_ms,
            }

    def update_cas_state(
        self,
        symbol: str,
        *,
        expected_revision: int,
        **fields: Any,
    ) -> Dict[str, Any]:
        canon = _canonical_symbol(symbol)
        self.get_cas_state(canon)
        allowed = {
            "position_uid", "side", "status", "manual_review",
            "reconciliation_required", "manual_review_reason",
            "wave_id", "wave_direction", "wave_started_at",
            "re_entry_count_in_wave", "last_exit_reason", "last_exit_candle_ts",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at_ms"] = _now_ms()
        set_clauses = ", ".join(f"{k} = ?" for k in updates) + ", revision = revision + 1"
        params = list(updates.values()) + [canon, int(expected_revision)]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE execution_state_cas SET {set_clauses} WHERE symbol = ? AND revision = ?",
                params,
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise SQLiteCASConflictError(
                    f"CAS revision conflict for {canon}: expected={expected_revision}"
                )
            conn.execute("COMMIT")
        return self.get_cas_state(canon)

    def mark_manual_review(
        self, symbol: str, reason: str, *, reconciliation_required: bool = True,
    ) -> Dict[str, Any]:
        state = self.get_cas_state(symbol)
        return self.update_cas_state(
            symbol,
            expected_revision=int(state["revision"]),
            manual_review=1,
            reconciliation_required=1 if reconciliation_required else int(state.get("reconciliation_required", 0)),
            manual_review_reason=str(reason or "MANUAL_REVIEW_REQUIRED")[:500],
        )

    def clear_manual_review(self, symbol: str) -> Dict[str, Any]:
        state = self.get_cas_state(symbol)
        return self.update_cas_state(
            symbol,
            expected_revision=int(state["revision"]),
            manual_review=0,
            reconciliation_required=0,
            manual_review_reason="",
        )

    def create_transaction(
        self,
        *,
        transaction_id: Optional[str] = None,
        flip_transaction_id: str = "",
        symbol: str,
        position_uid: str = "",
        action: str,
        stage: str,
        orig_side: str = "",
        new_side: str = "",
        requested_qty: float = 0.0,
        result_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        tx_id = str(transaction_id or uuid.uuid4().hex)
        canon = _canonical_symbol(symbol)
        now_ms = _now_ms()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM execution_transactions WHERE transaction_id = ?", (tx_id,),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            conn.execute(
                """
                INSERT INTO execution_transactions (
                    transaction_id, flip_transaction_id, symbol, position_uid,
                    action, stage, orig_side, new_side, requested_qty,
                    filled_qty, remaining_qty, avg_price, result_json,
                    revision, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, 0.0, ?, 1, ?, ?)
                """,
                (
                    tx_id, str(flip_transaction_id or ""), canon, str(position_uid or ""),
                    str(action), str(stage), str(orig_side or ""), str(new_side or ""),
                    float(requested_qty or 0.0), float(requested_qty or 0.0),
                    json.dumps(result_meta or {}, ensure_ascii=False),
                    now_ms, now_ms,
                ),
            )
            row = conn.execute(
                "SELECT * FROM execution_transactions WHERE transaction_id = ?", (tx_id,),
            ).fetchone()
            return dict(row)

    def advance_transaction(
        self,
        transaction_id: str,
        *,
        expected_revision: int,
        stage: str,
        position_uid: Optional[str] = None,
        filled_qty: Optional[float] = None,
        remaining_qty: Optional[float] = None,
        avg_price: Optional[float] = None,
        result_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        updates: Dict[str, Any] = {
            "stage": str(stage),
            "updated_at_ms": _now_ms(),
        }
        if position_uid is not None:
            updates["position_uid"] = str(position_uid)
        if filled_qty is not None:
            updates["filled_qty"] = float(filled_qty)
        if remaining_qty is not None:
            updates["remaining_qty"] = float(remaining_qty)
        if avg_price is not None:
            updates["avg_price"] = float(avg_price)
        if result_meta is not None:
            updates["result_json"] = json.dumps(result_meta, ensure_ascii=False)
        set_clauses = ", ".join(f"{k} = ?" for k in updates) + ", revision = revision + 1"
        params = list(updates.values()) + [str(transaction_id), int(expected_revision)]
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                f"UPDATE execution_transactions SET {set_clauses} WHERE transaction_id = ? AND revision = ?",
                params,
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise SQLiteCASConflictError(
                    f"Transaction CAS conflict for {transaction_id}: expected={expected_revision}"
                )
            conn.execute("COMMIT")
            row = conn.execute(
                "SELECT * FROM execution_transactions WHERE transaction_id = ?",
                (str(transaction_id),),
            ).fetchone()
            return dict(row)

    def claim_close_transaction(
        self, *, symbol: str, position_uid: str, side: str, requested_qty: float,
    ) -> Optional[Dict[str, Any]]:
        """Claim a full close once; the claim itself does not authorize submission."""
        canon = _canonical_symbol(symbol)
        uid = str(position_uid or "").strip()
        direction = str(side or "").upper()
        try:
            qty = float(requested_qty)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid close claim quantity") from exc
        if not canon or not uid or direction not in ("LONG", "SHORT") or not math.isfinite(qty) or qty <= 0:
            raise ValueError("Invalid close claim identity or quantity")
        digest = hashlib.sha256(
            json.dumps([canon, uid], ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        transaction_id = f"close-{digest}"
        now_ms = _now_ms()
        placeholders = ",".join("?" for _ in SAGA_ACTIVE_STAGES)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT position_uid, side, status, manual_review, reconciliation_required "
                "FROM execution_state_cas WHERE symbol = ?",
                (canon,),
            ).fetchone()
            unresolved = conn.execute(
                f"SELECT 1 FROM execution_transactions WHERE symbol = ? "
                f"AND stage IN ({placeholders}) LIMIT 1",
                [canon, *SAGA_ACTIVE_STAGES],
            ).fetchone()
            if (
                state is None or state["position_uid"] != uid or state["side"] != direction
                or state["status"] != "OPEN" or state["manual_review"]
                or state["reconciliation_required"] or unresolved is not None
            ):
                conn.execute("ROLLBACK")
                logger.warning("CLOSE_CLAIM_BLOCKED symbol=%s reason=STATE_OR_PENDING", canon)
                return None
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO execution_transactions (
                    transaction_id, symbol, position_uid, action, stage, orig_side,
                    requested_qty, remaining_qty, revision, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, 'CLOSE', 'CLOSE_CLAIMED', ?, ?, ?, 1, ?, ?)
                """,
                (transaction_id, canon, uid, direction, qty, qty, now_ms, now_ms),
            )
            if cursor.rowcount != 1:
                conn.execute("ROLLBACK")
                logger.warning("CLOSE_CLAIM_BLOCKED symbol=%s reason=ALREADY_CLAIMED", canon)
                return None
            row = conn.execute(
                "SELECT * FROM execution_transactions WHERE transaction_id = ?",
                (transaction_id,),
            ).fetchone()
            conn.execute("COMMIT")
            return dict(row)

    def get_transaction(self, transaction_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_transactions WHERE transaction_id = ?",
                (str(transaction_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_unresolved_transactions(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        placeholders = ",".join("?" for _ in SAGA_ACTIVE_STAGES)
        with self._connect() as conn:
            if symbol:
                canon = _canonical_symbol(symbol)
                rows = conn.execute(
                    f"SELECT * FROM execution_transactions WHERE symbol = ? AND stage IN ({placeholders}) ORDER BY created_at_ms ASC",
                    [canon] + list(SAGA_ACTIVE_STAGES),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT * FROM execution_transactions WHERE stage IN ({placeholders}) ORDER BY created_at_ms ASC",
                    list(SAGA_ACTIVE_STAGES),
                ).fetchall()
            return [dict(r) for r in rows]


@dataclass
class ReconciliationReport:
    symbol: str
    reconciled: bool
    reconciliation_required: bool
    manual_review: bool
    reasons: List[str] = field(default_factory=list)
    paper_account_state: Dict[str, Any] = field(default_factory=dict)
    state_machine_state: Dict[str, Any] = field(default_factory=dict)
    tracker_state: Dict[str, Any] = field(default_factory=dict)
    unresolved_transactions: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "reconciled": self.reconciled,
            "reconciliation_required": self.reconciliation_required,
            "manual_review": self.manual_review,
            "reasons": list(self.reasons),
            "paper_account_state": dict(self.paper_account_state),
            "state_machine_state": dict(self.state_machine_state),
            "tracker_state": dict(self.tracker_state),
            "unresolved_transactions": list(self.unresolved_transactions),
        }


def _extract_account_position(account: Any, symbol: str) -> Optional[Dict[str, Any]]:
    if account is None:
        return None
    positions = getattr(account, "positions", None)
    if not isinstance(positions, dict):
        return None
    canon = _canonical_symbol(symbol)
    for k, pos in positions.items():
        if not isinstance(pos, dict):
            continue
        if _canonical_symbol(pos.get("symbol") or k) == canon:
            qty = float(pos.get("qty", pos.get("amount", 0.0)) or 0.0)
            if abs(qty) > 0:
                return pos
    return None


def _extract_account_uid(account: Any, symbol: str, pos: Optional[Dict[str, Any]]) -> str:
    if isinstance(pos, dict):
        uid = str(pos.get("position_uid") or pos.get("position_id") or "")
        if uid:
            return uid
    meta_map = getattr(account, "position_meta", None) if account is not None else None
    if isinstance(meta_map, dict):
        canon = _canonical_symbol(symbol)
        for k, m in meta_map.items():
            if isinstance(m, dict) and _canonical_symbol(k) == canon:
                uid = str(m.get("position_uid") or m.get("position_id") or "")
                if uid:
                    return uid
    return ""


def reconcile_three_way_startup(
    symbol: str,
    account: Any,
    state_machine: Any,
    tracker: Any,
    *,
    store: Optional[SQLiteExecutionStore] = None,
    persist: bool = True,
) -> ReconciliationReport:
    """Idempotent startup 3-way reconciliation across PaperAccount, StateMachine, and Tracker.

    Never auto-creates positions, never deletes OPEN records, and never fabricates CLOSE events.
    Any mismatch or UNKNOWN/incomplete transaction triggers RECONCILIATION_REQUIRED=True & MANUAL_REVIEW=True.
    """
    canon = _canonical_symbol(symbol)
    reasons: List[str] = []

    cas_state = store.get_cas_state(canon) if store is not None else {}
    unresolved_txs = store.get_unresolved_transactions(canon) if store is not None else []

    acct_pos = _extract_account_position(account, canon)
    acct_uid = _extract_account_uid(account, canon, acct_pos)
    acct_side = str(acct_pos.get("side") or "").upper() if acct_pos else ""
    acct_qty = abs(float(acct_pos.get("qty", acct_pos.get("amount", 0.0)) or 0.0)) if acct_pos else 0.0

    sm_pos = getattr(state_machine, "current_position", None) if state_machine is not None else None
    sm_status = str(getattr(getattr(state_machine, "status", None), "value", getattr(state_machine, "status", "NONE")) or "NONE")
    sm_extra = (getattr(sm_pos, "extra", None) or {}) if sm_pos is not None else {}
    sm_uid = str(
        getattr(state_machine, "position_uid", "") or sm_extra.get("position_uid") or sm_extra.get("position_id") or ""
    ) if sm_pos is not None else ""
    sm_side = str(getattr(getattr(sm_pos, "side", None), "value", getattr(sm_pos, "side", "")) or "").upper() if sm_pos is not None else ""
    sm_qty = abs(float(getattr(sm_pos, "qty", 0.0) or 0.0)) if sm_pos is not None else 0.0

    tracker_open = tracker.get_open_position_records(canon) if tracker is not None else []
    if tracker is not None and not tracker_open and symbol != canon:
        tracker_open = tracker.get_open_position_records(symbol)

    # 2026-11-29 修正：區分「硬性不一致原因」與「殘留旗標」。
    # 舊版把既有 manual_review / reconciliation_required 旗標直接當原因加入，
    # 導致旗標自我延續（self-latching）：一旦卡死就永遠無法自愈。
    # 現行語義：旗標是三方實際狀態的派生值，每輪重算；三方一致即自動清除（self-heal）。
    stale_flags = (
        bool(cas_state.get("manual_review"))
        or bool(cas_state.get("reconciliation_required"))
        or bool(getattr(account, "manual_review", False))
        or bool(getattr(account, "reconciliation_required", False))
        or bool(getattr(state_machine, "manual_review", False))
        or bool(getattr(state_machine, "reconciliation_required", False))
    )

    if canon in getattr(account, "closing_lock", set()):
        reasons.append("ACCOUNT_CLOSING_LOCK_ACTIVE_ON_RECONCILE")
    if unresolved_txs:
        stages = ",".join(f"{tx.get('action')}:{tx.get('stage')}" for tx in unresolved_txs)
        reasons.append(f"UNRESOLVED_SAGA_TRANSACTIONS:{stages}")

    # 3-way presence check
    has_acct = acct_pos is not None
    has_sm = sm_pos is not None and sm_status in ("OPEN", "CLOSING")
    has_tracker = len(tracker_open) > 0

    tr_uid = ""
    tr_side = ""
    tr_qty = 0.0
    if len(tracker_open) > 1:
        reasons.append(f"TRACKER_MULTIPLE_OPEN_RECORDS:{len(tracker_open)}")

    if has_acct != has_sm or has_acct != has_tracker or has_sm != has_tracker:
        # Special case: if PaperAccount is empty (not synced yet in unit tests that pass an empty PaperAccount
        # while sm & tracker agree? Wait: if PaperAccount is explicitly passed and has no positions while Tracker has OPEN,
        # spec 2.2 explicitly states: "PaperAccount 無持倉，但 Tracker 有 OPEN -> RECONCILIATION_REQUIRED=True, MANUAL_REVIEW=True"!)
        reasons.append(
            f"THREE_WAY_PRESENCE_MISMATCH(account={has_acct},state_machine={has_sm},tracker={has_tracker})"
        )
    elif has_acct and has_sm and has_tracker:
        tr = tracker_open[0]
        tr_snap = tr.extra.get("position_snapshot") if isinstance(tr.extra, dict) else None
        tr_uid = str(getattr(tr, "position_uid", None) or getattr(tr, "position_id", None) or "")
        tr_side = str((tr_snap or {}).get("side") or tr.side or "").upper()
        tr_qty = abs(float((tr_snap or {}).get("qty", tr.qty) or 0.0))

        if acct_side != sm_side or acct_side != tr_side:
            reasons.append(f"SIDE_MISMATCH(acct={acct_side},sm={sm_side},tracker={tr_side})")
        if acct_uid and sm_uid and acct_uid != sm_uid:
            reasons.append(f"UID_MISMATCH_ACCT_SM(acct={acct_uid},sm={sm_uid})")
        if sm_uid and tr_uid and sm_uid != tr_uid:
            reasons.append(f"UID_MISMATCH_SM_TRACKER(sm={sm_uid},tracker={tr_uid})")
        if not math.isclose(acct_qty, sm_qty, rel_tol=1e-4, abs_tol=1e-6):
            reasons.append(f"QTY_MISMATCH_ACCT_SM(acct={acct_qty},sm={sm_qty})")
        if not math.isclose(sm_qty, tr_qty, rel_tol=1e-4, abs_tol=1e-6):
            reasons.append(f"QTY_MISMATCH_SM_TRACKER(sm={sm_qty},tracker={tr_qty})")

    if sm_status == "CLOSING" and not has_acct and not has_tracker:
        reasons.append("STATE_MACHINE_STUCK_IN_CLOSING")

    # CAS is the submit/close lock's durable position identity. A conflicting
    # active CAS row is recoverable only when every position ledger independently
    # agrees on one current identity and no transaction or close lock is active.
    cas_status = str(cas_state.get("status") or "NONE").upper()
    cas_uid = str(cas_state.get("position_uid") or "")
    cas_side = str(cas_state.get("side") or "").upper()
    # A confirmed full close is authoritative evidence that an otherwise-flat
    # CAS OPEN row is stale.  Require every independent ledger to be flat and
    # reject partial, pending, mismatched, or anonymous close records.
    confirmed_close = None
    if cas_status == "OPEN" and cas_uid and tracker is not None:
        try:
            confirmed_close = tracker.get_closed_position_record(cas_uid)
        except Exception:
            confirmed_close = None
    close_extra = getattr(confirmed_close, "extra", None) or {}
    close_uid = str(
        getattr(confirmed_close, "position_uid", None)
        or getattr(confirmed_close, "position_id", None)
        or ""
    )
    close_side = str(getattr(confirmed_close, "side", "") or "").upper()
    close_symbol = _canonical_symbol(str(getattr(confirmed_close, "symbol", "") or ""))
    close_qty = abs(float(getattr(confirmed_close, "qty", 0.0) or 0.0))
    close_evidence_valid = bool(
        confirmed_close is not None
        and str(getattr(confirmed_close, "record_type", "")).upper() == "CLOSE"
        and str(getattr(confirmed_close, "execution_status", "")).upper() == "CONFIRMED"
        and str(close_extra.get("action", "CLOSE_ALL")).upper() == "CLOSE_ALL"
        and close_uid == cas_uid
        and close_side == cas_side
        and close_symbol == canon
        and close_qty > 0
        and float(getattr(confirmed_close, "entry_price", 0.0) or 0.0) > 0
        and float(getattr(confirmed_close, "exit_price", 0.0) or 0.0) > 0
    )
    expected_stale_cas_reason = (
        f"CAS_POSITION_MISMATCH(status=OPEN,uid={cas_uid},side={cas_side})"
    )
    cas_review_reason = str(cas_state.get("manual_review_reason") or "").strip()
    account_review_reason = str(getattr(account, "manual_review_reason", "") or "").strip()
    cas_flags = bool(
        cas_state.get("manual_review") or cas_state.get("reconciliation_required")
    )
    account_flags = bool(
        getattr(account, "manual_review", False)
        or getattr(account, "reconciliation_required", False)
    )
    state_machine_flags = bool(
        getattr(state_machine, "manual_review", False)
        or getattr(state_machine, "reconciliation_required", False)
    )
    allowed_review_reasons = {
        expected_stale_cas_reason,
        "PREEXISTING_MANUAL_REVIEW_FLAGS",
    }

    def is_cas_only_review_reason(reason: str) -> bool:
        parts = {part.strip() for part in reason.split(";") if part.strip()}
        return not parts or (
            expected_stale_cas_reason in parts
            and parts.issubset(allowed_review_reasons)
        )

    cas_review_reason_is_cas_only = is_cas_only_review_reason(cas_review_reason)
    account_review_reason_is_cas_only = is_cas_only_review_reason(account_review_reason)
    only_generated_cas_flags = bool(
        cas_review_reason_is_cas_only
        and account_review_reason_is_cas_only
        and (not cas_flags or expected_stale_cas_reason in cas_review_reason)
        and (not account_flags or expected_stale_cas_reason in account_review_reason)
        and (
            not state_machine_flags
            or expected_stale_cas_reason in cas_review_reason
            or expected_stale_cas_reason in account_review_reason
        )
    )
    verified_three_way_open = bool(
        has_acct and has_sm and sm_status == "OPEN"
        and len(tracker_open) == 1
        and not reasons
        and not unresolved_txs
        and canon not in getattr(account, "closing_lock", set())
        and acct_uid and sm_uid and tr_uid
        and acct_uid == sm_uid == tr_uid
        and acct_side == sm_side == tr_side
        and acct_side in ("LONG", "SHORT")
        and math.isclose(acct_qty, sm_qty, rel_tol=1e-4, abs_tol=1e-6)
        and math.isclose(sm_qty, tr_qty, rel_tol=1e-4, abs_tol=1e-6)
    )
    cas_replaced_by_verified_open = bool(
        persist
        and cas_status == "OPEN"
        and (cas_uid != sm_uid or cas_side != sm_side)
        and verified_three_way_open
        and only_generated_cas_flags
    )
    cas_flat_after_confirmed_close = bool(
        cas_status == "OPEN"
        and close_evidence_valid
        and not has_acct and not has_sm and not has_tracker
        and not unresolved_txs
        and canon not in getattr(account, "closing_lock", set())
        and only_generated_cas_flags
    )
    if cas_status == "CLOSING":
        reasons.append("CAS_CLOSE_IN_PROGRESS")
    elif (
        cas_status == "OPEN"
        and not cas_flat_after_confirmed_close
        and not cas_replaced_by_verified_open
        and (
            not has_acct or not has_sm or not has_tracker
            or cas_uid != sm_uid or cas_side != sm_side
        )
    ):
        reasons.append(
            f"CAS_POSITION_MISMATCH(status={cas_status},uid={cas_uid},side={cas_side})"
        )
    elif cas_status == "CLOSED" and (
        has_acct or has_sm or has_tracker or cas_uid or cas_side
    ):
        # CLOSED is a legacy terminal flat marker written by the offline paper
        # close path. It is safe to normalize only when all three ledgers and
        # the CAS identity are flat; otherwise keep the fail-closed halt.
        reasons.append("CAS_CLOSED_WITH_POSITION_OR_IDENTITY")
    elif cas_status not in ("OPEN", "CLOSING", "CLOSED", "NONE"):
        reasons.append(f"CAS_UNKNOWN_STATUS:{cas_status}")
    elif cas_status == "NONE" and (cas_uid or cas_side):
        reasons.append(f"CAS_STALE_POSITION_IDENTITY(uid={cas_uid},side={cas_side})")

    needs_review = len(reasons) > 0
    if needs_review:
        report_reasons = list(reasons)
        if stale_flags:
            report_reasons.append("PREEXISTING_MANUAL_REVIEW_FLAGS")
        joined = "; ".join(report_reasons)
        logger.critical(
            "🛑 [RECONCILIATION_REQUIRED] symbol=%s MANUAL_REVIEW=True reasons=%s",
            canon, joined,
        )
        if account is not None:
            account.manual_review = True
            account.reconciliation_required = True
            account.manual_review_reason = joined
        if state_machine is not None:
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                try:
                    state_machine.save()
                except Exception:
                    pass
        if store is not None and not bool(cas_state.get("manual_review")):
            try:
                store.mark_manual_review(canon, joined, reconciliation_required=True)
            except SQLiteCASConflictError:
                pass
        report_reasons_out = report_reasons
    else:
        # Publish the already-verified 3-way position into the CAS row used by
        # close claims. This repairs legacy rows left at NONE after a restart
        # without guessing: presence/identity must already agree across all
        # three ledgers above.
        desired_cas = {
            "position_uid": sm_uid if has_sm else "",
            "side": sm_side if has_sm else "",
            "status": "OPEN" if has_sm else "NONE",
            "manual_review": 0,
            "reconciliation_required": 0,
            "manual_review_reason": "",
        }
        if any(cas_state.get(key) != value for key, value in desired_cas.items()):
            try:
                cas_state = store.update_cas_state(
                    canon,
                    expected_revision=int(cas_state.get("revision", 0)),
                    **desired_cas,
                ) if store is not None else cas_state
            except SQLiteCASConflictError:
                conflict_reason = "CAS_RECONCILIATION_CONFLICT"
                logger.critical("🛑 [RECONCILIATION_REQUIRED] symbol=%s reason=%s", canon, conflict_reason)
                return ReconciliationReport(
                    symbol=canon,
                    reconciled=False,
                    reconciliation_required=True,
                    manual_review=True,
                    reasons=[conflict_reason],
                    paper_account_state={"has_position": has_acct, "side": acct_side, "qty": acct_qty, "uid": acct_uid},
                    state_machine_state={"has_position": has_sm, "status": sm_status, "side": sm_side, "qty": sm_qty, "uid": sm_uid},
                    tracker_state={"open_count": len(tracker_open), "open_uids": [getattr(r, "position_id", "") for r in tracker_open]},
                    unresolved_transactions=unresolved_txs,
                )
        if cas_replaced_by_verified_open:
            logger.warning(
                "✅ [CAS_STALE_OPEN_REPAIRED] symbol=%s old active identity replaced "
                "from matching PaperAccount/StateMachine/Tracker ledgers",
                canon,
            )
        # 2026-11-29 修正：三方一致且無未結交易時，自動清除過期殘留旗標。
        # 只有仍有實際 mismatch、UNKNOWN 交易或關閉鎖時才維持人工覆核。
        if stale_flags:
            if persist:
                if account is not None:
                    account.manual_review = False
                    account.reconciliation_required = False
                    if hasattr(account, "manual_review_reason"):
                        account.manual_review_reason = ""
                if state_machine is not None:
                    state_machine.manual_review = False
                    state_machine.reconciliation_required = False
                    if hasattr(state_machine, "save"):
                        try:
                            state_machine.save()
                        except Exception:
                            pass
                save_state = getattr(account, "save_state", None) if account is not None else None
                if callable(save_state):
                    try:
                        save_state()
                    except Exception:
                        pass
                logger.info(
                    "✅ [RECONCILE_FLAGS_CLEARED] symbol=%s 三方持倉一致且無未結交易，已清除殘留鎖定",
                    canon,
                )
            else:
                logger.warning(
                    "🔒 [RECONCILE_FLAGS_PRESERVED] symbol=%s persist=False 不執行旗標清除",
                    canon,
                )
                return ReconciliationReport(
                    symbol=canon,
                    reconciled=False,
                    reconciliation_required=True,
                    manual_review=True,
                    reasons=["PREEXISTING_MANUAL_REVIEW_FLAGS_PRESERVED"],
                    paper_account_state={"has_position": has_acct, "side": acct_side, "qty": acct_qty, "uid": acct_uid},
                    state_machine_state={"has_position": has_sm, "status": sm_status, "side": sm_side, "qty": sm_qty, "uid": sm_uid},
                    tracker_state={"open_count": len(tracker_open), "open_uids": [getattr(r, "position_id", "") for r in tracker_open]},
                    unresolved_transactions=unresolved_txs,
                )
        report_reasons_out: List[str] = []

    return ReconciliationReport(
        symbol=canon,
        reconciled=not needs_review,
        reconciliation_required=needs_review,
        manual_review=needs_review,
        reasons=report_reasons_out,
        paper_account_state={"has_position": has_acct, "side": acct_side, "qty": acct_qty, "uid": acct_uid},
        state_machine_state={"has_position": has_sm, "status": sm_status, "side": sm_side, "qty": sm_qty, "uid": sm_uid},
        tracker_state={"open_count": len(tracker_open), "open_uids": [getattr(r, "position_id", "") for r in tracker_open]},
        unresolved_transactions=unresolved_txs,
    )


UNIFIED_ACTIONS = frozenset({
    "OPEN_LONG",
    "OPEN_SHORT",
    "CLOSE_LONG",
    "CLOSE_SHORT",
    "FLIP_TO_LONG",
    "FLIP_TO_SHORT",
    "REENTRY_LONG",
    "REENTRY_SHORT",
})


@dataclass
class FlipSagaResult:
    success: bool
    stage: str
    flip_transaction_id: str
    close_transaction_id: str = ""
    open_transaction_id: str = ""
    old_position_uid: str = ""
    new_position_uid: str = ""
    confirmed_old_position_qty: float = 0.0
    opened_qty: float = 0.0
    manual_review: bool = False
    reason: str = ""


def _sync_paper_account_open(
    account: Any,
    symbol: str,
    *,
    side: str,
    entry_price: float,
    qty: float,
    leverage: float,
    margin: float,
    position_uid: str,
    open_timestamp_ms: Optional[float] = None,
    tracker_balance: Optional[float] = None,
    persist: bool = True,
) -> None:
    if account is None or not hasattr(account, "positions"):
        return
    canon = _canonical_symbol(symbol)
    for k in list(account.positions.keys()):
        if _canonical_symbol(k) == canon and k != symbol:
            account.positions.pop(k, None)
    existing_position = account.positions.get(symbol, {})
    existing_meta = (
        account.position_meta.get(symbol, {})
        if isinstance(getattr(account, "position_meta", None), dict)
        else {}
    )
    same_position = (
        isinstance(existing_position, dict)
        and str(
            existing_position.get("position_uid")
            or existing_position.get("position_id")
            or ""
        ) == str(position_uid)
    )
    same_meta = (
        isinstance(existing_meta, dict)
        and str(existing_meta.get("position_uid") or existing_meta.get("position_id") or "")
        == str(position_uid)
    )
    previous_position = existing_position if same_position else {}
    previous_meta = existing_meta if same_meta else {}
    raw_open_ms = open_timestamp_ms
    if raw_open_ms is None:
        for source in (previous_position, previous_meta):
            raw_open_ms = source.get("open_timestamp_ms")
            if raw_open_ms is None:
                raw_seconds = source.get("open_timestamp")
                if raw_seconds is not None:
                    try:
                        raw_open_ms = float(raw_seconds) * 1000.0
                    except (TypeError, ValueError, OverflowError):
                        raw_open_ms = None
            if raw_open_ms is not None:
                break
    try:
        open_ms = float(raw_open_ms)
    except (TypeError, ValueError, OverflowError):
        open_ms = 0.0
    if not math.isfinite(open_ms) or open_ms <= 0:
        open_ms = 0.0
    open_seconds = open_ms / 1000.0 if open_ms else None
    account.positions[symbol] = {
        **(previous_position if isinstance(previous_position, dict) else {}),
        "symbol": symbol,
        "side": side,
        "qty": float(qty),
        "entry_price": float(entry_price),
        "leverage": float(leverage),
        "margin": round(float(margin), 8),
        "position_id": position_uid,
        "position_uid": position_uid,
        "open_timestamp": open_seconds,
        "open_timestamp_ms": open_ms or None,
    }
    if isinstance(getattr(account, "position_meta", None), dict):
        account.position_meta[symbol] = {
            **(previous_meta if isinstance(previous_meta, dict) else {}),
            "position_id": position_uid,
            "position_uid": position_uid,
            "side": side,
            "entry_price": float(entry_price),
            "open_timestamp": open_seconds,
            "open_timestamp_ms": open_ms or None,
        }
    if tracker_balance is not None and hasattr(account, "balance"):
        remaining_margins = sum(
            float(p.get("margin", 0.0)) for p in account.positions.values()
        )
        account.balance = max(0.0, float(tracker_balance) - remaining_margins)
        if hasattr(account, "get_available_balance"):
            account.available_balance = account.get_available_balance()
    if persist and hasattr(account, "save_state"):
        try:
            account.save_state()
        except Exception:
            pass


def _sync_paper_account_close(
    account: Any,
    symbol: str,
    *,
    closed_side: str,
    tracker_balance: Optional[float] = None,
    tracker_initial_balance: Optional[float] = None,
    persist: bool = True,
) -> None:
    if account is None:
        return
    canon = _canonical_symbol(symbol)
    if isinstance(getattr(account, "positions", None), dict):
        account.positions.pop(symbol, None)
        for k in list(account.positions.keys()):
            if _canonical_symbol(k) == canon:
                account.positions.pop(k, None)
    if isinstance(getattr(account, "position_meta", None), dict):
        account.position_meta.pop(symbol, None)
        for k in list(account.position_meta.keys()):
            if _canonical_symbol(k) == canon:
                account.position_meta.pop(k, None)
    if tracker_balance is not None and hasattr(account, "balance"):
        remaining_margins = sum(
            float(p.get("margin", 0.0)) for p in getattr(account, "positions", {}).values()
        )
        account.balance = max(0.0, float(tracker_balance) - remaining_margins)
        if hasattr(account, "get_available_balance"):
            account.available_balance = account.get_available_balance()
        if tracker_initial_balance is not None:
            account.realized_pnl = float(tracker_balance - tracker_initial_balance)
    if isinstance(getattr(account, "last_closed_at", None), dict):
        account.last_closed_at[symbol] = time.time()
    if isinstance(getattr(account, "last_closed_side", None), dict):
        account.last_closed_side[symbol] = closed_side
    if persist and hasattr(account, "save_state"):
        try:
            account.save_state()
        except Exception:
            pass


class UnifiedExecutionCoordinator:
    """Single execution authority coordinating Gateway, SQLite CAS Saga, StateMachine, Tracker, and PaperAccount."""

    def __init__(self, store: Optional[SQLiteExecutionStore] = None):
        self.store = store

    async def execute_atomic_flip(
        self,
        *,
        gateway: Any,
        account: Any,
        state_machine: Any,
        tracker: Any,
        symbol: str,
        close_intent: Any,
        open_intent: Any,
        current_price: float,
        taker_fee_rate: float,
        leverage: float,
        candle_open_ms: int,
        atr: float = 0.0,
        wave_id: str = "",
        persist: bool = True,
        open_risk_validator: Optional[Any] = None,
    ) -> FlipSagaResult:
        """Execute an atomic CLOSE -> confirm qty==0 -> OPEN flip saga with SQLite CAS persistence."""
        pos = getattr(state_machine, "current_position", None)
        if pos is None or float(getattr(pos, "qty", 0.0) or 0.0) <= 0.0:
            return FlipSagaResult(
                success=False,
                stage="FAILED",
                flip_transaction_id="",
                reason="NO_ACTIVE_POSITION_TO_FLIP",
            )

        if (
            getattr(account, "manual_review", False)
            or getattr(account, "reconciliation_required", False)
            or getattr(state_machine, "manual_review", False)
            or getattr(state_machine, "reconciliation_required", False)
        ):
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id="",
                manual_review=True,
                reason="BLOCKED_MANUAL_REVIEW_ACTIVE",
            )

        canon = _canonical_symbol(symbol)
        if canon in getattr(account, "closing_lock", set()) or symbol in getattr(account, "closing_lock", set()):
            return FlipSagaResult(
                success=False,
                stage="FAILED",
                flip_transaction_id="",
                reason="BLOCKED_CLOSING_LOCK_ACTIVE",
            )

        orig_qty = abs(float(pos.qty))
        orig_side = pos.side.value
        new_side = open_intent.side.value
        flip_action = f"FLIP_TO_{new_side}"
        old_uid = str(
            getattr(state_machine, "position_uid", "")
            or (pos.extra or {}).get("position_uid")
            or (pos.extra or {}).get("position_id")
            or ""
        )
        flip_tx_id = uuid.uuid4().hex
        close_tx_id = f"{flip_tx_id}:CLOSE"
        open_tx_id = f"{flip_tx_id}:OPEN"

        # 1. Persist FLIP_PREPARED
        tx_rec = None
        if self.store is not None:
            tx_rec = self.store.create_transaction(
                transaction_id=flip_tx_id,
                flip_transaction_id=flip_tx_id,
                symbol=symbol,
                position_uid=old_uid,
                action=flip_action,
                stage="FLIP_PREPARED",
                orig_side=orig_side,
                new_side=new_side,
                requested_qty=orig_qty,
            )

        closing_lock = getattr(account, "closing_lock", None)
        if isinstance(closing_lock, set):
            closing_lock.add(symbol)
        state_machine.on_close_initiated()

        # 2. Persist CLOSE_SUBMITTED & submit CLOSE
        if self.store is not None and tx_rec is not None:
            tx_rec = self.store.advance_transaction(
                flip_tx_id,
                expected_revision=int(tx_rec["revision"]),
                stage="CLOSE_SUBMITTED",
            )

        try:
            close_res = await gateway.execute_intent(close_intent, position=pos, current_price=current_price)
        except Exception as exc:
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="CLOSE_SUBMITTED_UNKNOWN",
                    result_meta={"error": repr(exc)},
                )
                self.store.mark_manual_review(canon, f"FLIP_CLOSE_UNKNOWN:{exc}")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=orig_qty,
                manual_review=True,
                reason=f"CLOSE_UNKNOWN:{exc}",
            )

        close_status = str(getattr(close_res, "status", "") or "").upper()
        if close_status in {
            "UNKNOWN", "POSITION_REMAINS", "PENDING", "NEW", "OPEN",
        }:
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="CLOSE_SUBMITTED_UNKNOWN",
                    result_meta={
                        "order_id": getattr(close_res, "order_id", ""),
                        "status": close_status,
                        "filled_qty": getattr(close_res, "filled_qty", 0.0),
                    },
                )
                self.store.mark_manual_review(canon, "FLIP_CLOSE_STATUS_UNKNOWN")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=orig_qty,
                manual_review=True,
                reason=f"CLOSE_STATUS_{close_status}",
            )

        raw_filled_qty = getattr(close_res, "filled_qty", None)
        if raw_filled_qty is None:
            raw_filled_qty = getattr(close_res, "qty", None)
        try:
            filled_close_qty = abs(float(raw_filled_qty))
        except (TypeError, ValueError, OverflowError):
            filled_close_qty = 0.0
        fill_tolerance = max(1e-8, orig_qty * 1e-8)
        partial_close = close_status == "PARTIALLY_FILLED"
        fill_is_partial = (
            math.isfinite(filled_close_qty)
            and filled_close_qty > fill_tolerance
            and filled_close_qty < orig_qty - fill_tolerance
        )
        fill_is_complete = (
            math.isfinite(filled_close_qty)
            and filled_close_qty >= orig_qty - fill_tolerance
        )
        if (partial_close and not fill_is_partial) or (
            not partial_close
            and getattr(close_res, "success", False)
            and not fill_is_complete
        ):
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="CLOSE_SUBMITTED_UNKNOWN",
                    result_meta={
                        "order_id": getattr(close_res, "order_id", ""),
                        "status": close_status,
                        "filled_qty": filled_close_qty,
                    },
                )
                self.store.mark_manual_review(canon, "FLIP_CLOSE_FILL_UNCONFIRMED")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=orig_qty,
                manual_review=True,
                reason="CLOSE_FILL_UNCONFIRMED",
            )

        filled_close_qty = min(filled_close_qty, orig_qty)
        close_exec_price = float(getattr(close_res, "price", 0.0) or current_price)
        remaining_old_qty = max(0.0, orig_qty - filled_close_qty)

        # Partial fill guard: if remaining_old_qty > 1e-8, settle partial & REFUSE opposite open
        if remaining_old_qty > 1e-8:
            from core.models.trading_types import PositionStatus
            diff = (
                (close_exec_price - pos.entry_price)
                if orig_side == "LONG"
                else (pos.entry_price - close_exec_price)
            )
            partial_pnl = diff * filled_close_qty
            pos.qty = remaining_old_qty
            pos.margin = round(remaining_old_qty * pos.entry_price / max(leverage, 1.0), 8)
            pos.status = PositionStatus.OPEN
            state_machine.status = PositionStatus.OPEN
            if isinstance(closing_lock, set):
                closing_lock.discard(symbol)
            rem_snap = pos.to_dict()
            if tracker is not None:
                tracker.on_realized_pnl(
                    symbol=symbol,
                    side=orig_side,
                    entry_price=pos.entry_price,
                    exit_price=close_exec_price,
                    qty=filled_close_qty,
                    realized_pnl=partial_pnl,
                    reason=close_intent.reason,
                    extra={"action": "CLOSE_PARTIAL", "position_snapshot": rem_snap},
                    close_fee=filled_close_qty * close_exec_price * taker_fee_rate,
                    position_id=old_uid or None,
                    position_uid=old_uid or None,
                    trade_uid=f"{old_uid}:PARTIAL:{close_tx_id}" if old_uid else None,
                    transaction_id=close_tx_id,
                    flip_transaction_id=flip_tx_id,
                    wave_id=wave_id or None,
                    re_entry_count_in_wave=int(getattr(state_machine, "re_entry_count_in_wave", 0) or 0),
                )
            _sync_paper_account_open(
                account, symbol, side=orig_side, entry_price=pos.entry_price,
                qty=remaining_old_qty, leverage=leverage, margin=pos.margin,
                position_uid=old_uid,
                open_timestamp_ms=pos.open_timestamp_ms,
                tracker_balance=tracker.current_balance if tracker else None,
                persist=persist,
            )
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="CLOSE_SUBMITTED_UNKNOWN",
                    filled_qty=filled_close_qty,
                    remaining_qty=remaining_old_qty,
                    avg_price=close_exec_price,
                    result_meta={"reason": "PARTIAL_CLOSE_REQUIRES_RECONCILIATION"},
                )
                self.store.mark_manual_review(canon, "FLIP_PARTIAL_CLOSE_REQUIRES_RECONCILIATION")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=remaining_old_qty,
                manual_review=True,
                reason="PARTIAL_CLOSE_REQUIRES_RECONCILIATION",
            )

        if not getattr(close_res, "success", False):
            # CLOSE FAILED -> restore original OPEN state, do NOT open opposite
            from core.models.trading_types import PositionStatus
            state_machine.status = PositionStatus.OPEN
            pos.status = PositionStatus.OPEN
            if isinstance(closing_lock, set):
                closing_lock.discard(symbol)
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="FAILED",
                    result_meta={"close_message": getattr(close_res, "message", "")},
                )
            return FlipSagaResult(
                success=False,
                stage="FAILED",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=orig_qty,
                reason=f"CLOSE_FAILED:{getattr(close_res, 'message', '')}",
            )

        # Full CLOSE confirmed (confirmed_old_position_qty == 0)
        diff = (
            (close_exec_price - pos.entry_price)
            if orig_side == "LONG"
            else (pos.entry_price - close_exec_price)
        )
        realized_pnl = diff * orig_qty
        close_fee = orig_qty * close_exec_price * taker_fee_rate
        if tracker is not None:
            tracker.on_realized_pnl(
                symbol=symbol,
                side=orig_side,
                entry_price=pos.entry_price,
                exit_price=close_exec_price,
                qty=orig_qty,
                realized_pnl=realized_pnl,
                reason=close_intent.reason,
                extra={"action": "CLOSE_ALL", "open_timestamp_ms": pos.open_timestamp_ms},
                close_fee=close_fee,
                position_id=old_uid or None,
                position_uid=old_uid or None,
                trade_uid=f"{old_uid}:CLOSE" if old_uid else None,
                transaction_id=close_tx_id,
                flip_transaction_id=flip_tx_id,
                wave_id=wave_id or None,
                re_entry_count_in_wave=int(getattr(state_machine, "re_entry_count_in_wave", 0) or 0),
            )
        state_machine.on_close_completed(
            realized_pnl=realized_pnl,
            timestamp_ms=int(getattr(close_res, "timestamp_ms", 0) or _now_ms()),
            reason=close_intent.reason,
            exit_price=close_exec_price,
        )
        state_machine.last_exit_candle_ts = int(candle_open_ms)
        state_machine.flip_transaction_id = flip_tx_id
        _sync_paper_account_close(
            account,
            symbol,
            closed_side=orig_side,
            tracker_balance=tracker.current_balance if tracker else None,
            tracker_initial_balance=tracker.initial_balance if tracker else None,
            persist=persist,
        )
        if isinstance(closing_lock, set):
            closing_lock.discard(symbol)
        if persist and hasattr(state_machine, "save"):
            state_machine.save()

        if self.store is not None and tx_rec is not None:
            tx_rec = self.store.advance_transaction(
                flip_tx_id,
                expected_revision=int(tx_rec["revision"]),
                stage="CLOSE_CONFIRMED",
                filled_qty=orig_qty,
                remaining_qty=0.0,
                avg_price=close_exec_price,
            )

        # 3. Validate opposite OPEN risk & sizing before submitting OPEN
        if callable(open_risk_validator):
            risk_ok, risk_reason = open_risk_validator(open_intent)
            if not risk_ok:
                if self.store is not None and tx_rec is not None:
                    self.store.advance_transaction(
                        flip_tx_id,
                        expected_revision=int(tx_rec["revision"]),
                        stage="CLOSE_ONLY_FLAT",
                        result_meta={"open_blocked_reason": risk_reason},
                    )
                return FlipSagaResult(
                    success=False,
                    stage="CLOSE_ONLY_FLAT",
                    flip_transaction_id=flip_tx_id,
                    close_transaction_id=close_tx_id,
                    old_position_uid=old_uid,
                    confirmed_old_position_qty=0.0,
                    reason=f"OPEN_RISK_BLOCKED:{risk_reason}",
                )

        # 4. Persist OPEN_SUBMITTED & submit opposite OPEN
        if self.store is not None and tx_rec is not None:
            tx_rec = self.store.advance_transaction(
                flip_tx_id,
                expected_revision=int(tx_rec["revision"]),
                stage="OPEN_SUBMITTED",
            )

        try:
            open_res = await gateway.execute_intent(open_intent, position=None, current_price=current_price)
        except Exception as exc:
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="OPEN_SUBMITTED_UNKNOWN",
                    result_meta={"error": repr(exc)},
                )
                self.store.mark_manual_review(canon, f"FLIP_OPEN_UNKNOWN:{exc}")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                open_transaction_id=open_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=0.0,
                manual_review=True,
                reason=f"OPEN_UNKNOWN:{exc}",
            )

        open_status = str(getattr(open_res, "status", "") or "").upper()
        if open_status in {
            "UNKNOWN", "PARTIALLY_FILLED", "PENDING", "NEW", "OPEN",
        }:
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="OPEN_SUBMITTED_UNKNOWN",
                )
                self.store.mark_manual_review(canon, "FLIP_OPEN_STATUS_UNKNOWN")
            if account is not None:
                account.manual_review = True
                account.reconciliation_required = True
            state_machine.manual_review = True
            state_machine.reconciliation_required = True
            if persist and hasattr(state_machine, "save"):
                state_machine.save()
            return FlipSagaResult(
                success=False,
                stage="MANUAL_REVIEW",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                open_transaction_id=open_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=0.0,
                manual_review=True,
                reason=f"OPEN_STATUS_{open_status}",
            )

        if not getattr(open_res, "success", False):
            if self.store is not None and tx_rec is not None:
                self.store.advance_transaction(
                    flip_tx_id,
                    expected_revision=int(tx_rec["revision"]),
                    stage="CLOSE_ONLY_FLAT",
                    result_meta={"open_failed_message": getattr(open_res, "message", "")},
                )
            return FlipSagaResult(
                success=False,
                stage="CLOSE_ONLY_FLAT",
                flip_transaction_id=flip_tx_id,
                close_transaction_id=close_tx_id,
                open_transaction_id=open_tx_id,
                old_position_uid=old_uid,
                confirmed_old_position_qty=0.0,
                reason=f"OPEN_FAILED:{getattr(open_res, 'message', '')}",
            )

        # 5. Opposite OPEN confirmed -> create new position_uid, reset profit lock & re_entry_count_in_wave=0
        new_uid = uuid.uuid4().hex
        open_qty = abs(float(getattr(open_res, "qty", 0.0) or 0.0))
        open_price = float(getattr(open_res, "price", 0.0) or current_price)
        open_ts_ms = int(getattr(open_res, "timestamp_ms", 0) or _now_ms())
        new_margin = open_qty * open_price / max(leverage, 1.0)
        open_fee = open_qty * open_price * taker_fee_rate

        extra = {
            "entry_reason": open_intent.reason,
            "entry_atr": float(atr),
            "signal_atr": float(atr),
            "position_id": new_uid,
            "position_uid": new_uid,
            "flip_transaction_id": flip_tx_id,
            "entry_candle_open_time_ms": candle_open_ms,
            "entry_candle_open_ts": candle_open_ms // 1000 if candle_open_ms else None,
            "initial_margin": new_margin,
            "entry_fee": open_fee,
            "peak_net_roi": 0.0,
            "locked_roi_floor": 0.0,
            "re_entry_count_in_wave": 0,
        }
        snap = {
            "symbol": symbol,
            "side": new_side,
            "status": "OPEN",
            "entry_price": open_price,
            "qty": open_qty,
            "leverage": leverage,
            "margin": round(new_margin, 8),
            "mark_price": open_price,
            "unrealized_pnl": 0.0,
            "open_timestamp_ms": open_ts_ms,
            "stop_loss_price": open_intent.suggested_sl_price,
            "take_profit_price": open_intent.suggested_tp_price,
            "extra": extra,
        }
        state_machine.re_entry_count_in_wave = 0
        state_machine.position_uid = new_uid
        state_machine.flip_transaction_id = flip_tx_id
        if tracker is not None:
            tracker.on_open(
                symbol=symbol,
                side=new_side,
                entry_price=open_price,
                qty=open_qty,
                open_fee=open_fee,
                reason=f"FLIP_TO_{new_side}",
                extra={"entry_reason": open_intent.reason, "position_snapshot": snap},
                position_id=new_uid,
                position_uid=new_uid,
                trade_uid=f"{new_uid}:OPEN",
                transaction_id=open_tx_id,
                flip_transaction_id=flip_tx_id,
                wave_id=wave_id or None,
                re_entry_count_in_wave=0,
            )
        state_machine.on_entry(
            side=open_intent.side,
            entry_price=open_price,
            qty=open_qty,
            leverage=leverage,
            margin=round(new_margin, 8),
            stop_loss_price=open_intent.suggested_sl_price,
            take_profit_price=open_intent.suggested_tp_price,
            timestamp_ms=open_ts_ms,
            extra=extra,
        )
        _sync_paper_account_open(
            account,
            symbol,
            side=new_side,
            entry_price=open_price,
            qty=open_qty,
            leverage=leverage,
            margin=new_margin,
            position_uid=new_uid,
            open_timestamp_ms=open_ts_ms,
            tracker_balance=tracker.current_balance if tracker else None,
            persist=persist,
        )
        if persist and hasattr(state_machine, "save"):
            state_machine.save()
        if self.store is not None and tx_rec is not None:
            self.store.advance_transaction(
                flip_tx_id,
                expected_revision=int(tx_rec["revision"]),
                stage="FLIP_COMPLETED",
                position_uid=new_uid,
                filled_qty=open_qty,
                remaining_qty=0.0,
                avg_price=open_price,
            )
            cas = self.store.get_cas_state(canon)
            self.store.update_cas_state(
                canon,
                expected_revision=int(cas["revision"]),
                position_uid=new_uid,
                side=new_side,
                status="OPEN",
                re_entry_count_in_wave=0,
            )

        return FlipSagaResult(
            success=True,
            stage="FLIP_COMPLETED",
            flip_transaction_id=flip_tx_id,
            close_transaction_id=close_tx_id,
            open_transaction_id=open_tx_id,
            old_position_uid=old_uid,
            new_position_uid=new_uid,
            confirmed_old_position_qty=0.0,
            opened_qty=open_qty,
            reason="FLIP_COMPLETED",
        )


def validate_market_data_quality(
    frame: Any,
    quote: Any,
    *,
    now_ms: Optional[int] = None,
    min_closed_bars: int = 15,
    max_quote_lag_ms: int = 180_000,
    max_jump_ratio: float = 0.15,
) -> Tuple[bool, str]:
    """Fail-Closed market data quality gate for OPEN, FLIP, and RE-ENTRY (Section 11)."""
    import pandas as pd

    try:
        q = float(quote)
    except (TypeError, ValueError, OverflowError):
        return False, "DATA_QUALITY_QUOTE_INVALID"
    if not math.isfinite(q) or q <= 0.0:
        return False, "DATA_QUALITY_QUOTE_INVALID"

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return False, "DATA_QUALITY_FRAME_EMPTY"

    if "is_closed" in frame.columns:
        closed = frame[frame["is_closed"] == True]  # noqa: E712
    else:
        closed = frame.iloc[:-1] if len(frame) > 1 else frame
    if len(closed) < min_closed_bars:
        return False, "DATA_QUALITY_INSUFFICIENT_CLOSED_BARS"

    required_cols = ("timestamp", "open", "high", "low", "close", "atr", "ma5", "ma15", "kc_middle", "kc_upper", "kc_lower")
    if not set(required_cols).issubset(closed.columns):
        return False, "DATA_QUALITY_MISSING_COLUMNS"

    recent = closed.tail(min_closed_bars)
    for col in required_cols:
        vals = pd.to_numeric(recent[col], errors="coerce").to_numpy(dtype=float)
        if not all(math.isfinite(float(v)) for v in vals):
            return False, f"DATA_QUALITY_NAN_OR_INF:{col}"
        if col != "timestamp" and any(float(v) <= 0.0 for v in vals):
            return False, f"DATA_QUALITY_NON_POSITIVE:{col}"

    ts_vals = pd.to_numeric(recent["timestamp"], errors="coerce").to_numpy(dtype=float)
    for i in range(1, len(ts_vals)):
        if ts_vals[i] <= ts_vals[i - 1]:
            return False, "DATA_QUALITY_TIMESTAMP_DUPLICATE_OR_OUT_OF_ORDER"

    last_close = float(recent.iloc[-1]["close"])
    if last_close > 0 and abs(q - last_close) / last_close > max_jump_ratio:
        return False, "DATA_QUALITY_ABNORMAL_PRICE_JUMP"

    if now_ms is not None and now_ms > 0:
        last_ts = int(ts_vals[-1])
        if last_ts < 1e11:
            last_ts *= 1000
        if (now_ms - last_ts) > max_quote_lag_ms:
            return False, "DATA_QUALITY_STALE_QUOTE_OR_CANDLE"

    return True, "DATA_QUALITY_OK"


