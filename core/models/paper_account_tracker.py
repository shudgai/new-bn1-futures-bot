"""
Paper Account Tracker for Binance Futures Bot 2.0.

Provides dynamic notional order sizing, equity tracking, peak equity,
max drawdown calculation, and JSONL persistence for paper trading settlements.
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class PaperTradeRecord:
    timestamp: int
    datetime: str
    symbol: str
    side: str
    entry_price: float
    exit_price: float
    qty: float
    realized_pnl: float
    balance_after: float
    peak_balance: float
    drawdown_pct: float
    max_drawdown_pct: float
    reason: str
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PaperAccountTracker:
    """Tracks paper trading account equity, performance metrics, and dynamic position sizing."""

    def __init__(
        self,
        initial_balance: Optional[float] = None,
        order_fraction: Optional[float] = None,
        min_order_usdt: float = 5.0,
        max_order_usdt: Optional[float] = None,
        log_file_path: str = "logs/paper_trades.jsonl",
        auto_resume: bool = False,
    ):
        if initial_balance is None:
            initial_balance = float(os.getenv("PAPER_CAPITAL_USDT", "150.0"))
        if order_fraction is None:
            order_fraction = float(os.getenv("PAPER_ORDER_FRACTION", "0.98"))
        if max_order_usdt is None:
            max_order_usdt = float(os.getenv("MAX_ORDER_USDT", "1000.0"))

        self.initial_balance: float = float(initial_balance)
        self.current_balance: float = float(initial_balance)
        self.peak_balance: float = float(initial_balance)
        self.max_drawdown_pct: float = 0.0
        self.total_trades: int = 0
        self.winning_trades: int = 0
        self.losing_trades: int = 0
        self.breakeven_trades: int = 0
        self.total_realized_pnl: float = 0.0
        self.order_fraction: float = float(order_fraction)
        self.min_order_usdt: float = float(min_order_usdt)
        self.max_order_usdt: float = float(max_order_usdt)
        self.log_file_path: str = log_file_path
        self.trade_history: List[PaperTradeRecord] = []
        if auto_resume:
            self._load_from_jsonl()

    def _load_from_jsonl(self) -> None:
        """Resume account state from persistent JSONL trade log if exists."""
        target_path = os.path.abspath(self.log_file_path)
        if not os.path.exists(target_path):
            return
        try:
            with open(target_path, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            for line in lines:
                try:
                    data = json.loads(line)
                    bal = float(data.get("balance_after", self.current_balance))
                    peak = float(data.get("peak_balance", self.peak_balance))
                    max_dd = float(data.get("max_drawdown_pct", 0.0)) / 100.0
                    pnl = float(data.get("realized_pnl", 0.0))
                    self.current_balance = bal
                    self.peak_balance = max(self.peak_balance, peak)
                    self.max_drawdown_pct = max(self.max_drawdown_pct, max_dd)
                    self.total_realized_pnl += pnl
                    self.total_trades += 1
                    if pnl > 0.0001:
                        self.winning_trades += 1
                    elif pnl < -0.0001:
                        self.losing_trades += 1
                    else:
                        self.breakeven_trades += 1
                except Exception:
                    continue
        except Exception as exc:
            logger.warning("Failed to load historical paper trades from %s: %s", self.log_file_path, exc)

    def reset(self, initial_balance: Optional[float] = None) -> None:
        """Reset account tracker state."""
        bal = self.initial_balance if initial_balance is None else float(initial_balance)
        self.initial_balance = bal
        self.current_balance = bal
        self.peak_balance = bal
        self.max_drawdown_pct = 0.0
        self.total_trades = 0
        self.winning_trades = 0
        self.losing_trades = 0
        self.breakeven_trades = 0
        self.total_realized_pnl = 0.0
        self.trade_history.clear()

    def calculate_order_notional(
        self,
        balance: Optional[float] = None,
        order_fraction: Optional[float] = None,
    ) -> float:
        """
        Dynamically calculate order notional size in USDT based on account balance.
        Clamped between min_order_usdt (e.g. 5.0) and max_order_usdt (e.g. 20.0).
        """
        bal = self.current_balance if balance is None else float(balance)
        frac = self.order_fraction if order_fraction is None else float(order_fraction)

        target = bal * frac
        clamped = max(self.min_order_usdt, min(target, self.max_order_usdt))

        # If balance is critically low, do not allow order larger than balance
        if bal < self.min_order_usdt:
            return round(max(0.0, bal), 2)
        return round(clamped, 2)

    def on_realized_pnl(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        qty: float,
        realized_pnl: float,
        reason: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> PaperTradeRecord:
        """
        Settle trade PnL, update balance, peak, drawdown, and append record to JSONL.
        """
        self.total_trades += 1
        self.total_realized_pnl += realized_pnl
        self.current_balance += realized_pnl

        if realized_pnl > 0.0001:
            self.winning_trades += 1
        elif realized_pnl < -0.0001:
            self.losing_trades += 1
        else:
            self.breakeven_trades += 1

        if self.current_balance > self.peak_balance:
            self.peak_balance = self.current_balance

        current_dd = (
            (self.peak_balance - self.current_balance) / self.peak_balance
            if self.peak_balance > 0
            else 0.0
        )
        if current_dd > self.max_drawdown_pct:
            self.max_drawdown_pct = current_dd

        now = datetime.now(timezone.utc)
        record = PaperTradeRecord(
            timestamp=int(now.timestamp() * 1000),
            datetime=now.isoformat(),
            symbol=symbol,
            side=side,
            entry_price=round(entry_price, 6),
            exit_price=round(exit_price, 6),
            qty=round(qty, 4),
            realized_pnl=round(realized_pnl, 4),
            balance_after=round(self.current_balance, 4),
            peak_balance=round(self.peak_balance, 4),
            drawdown_pct=round(current_dd * 100, 2),
            max_drawdown_pct=round(self.max_drawdown_pct * 100, 2),
            reason=reason,
            extra=extra or {},
        )
        self.trade_history.append(record)
        self._append_to_jsonl(record)

        logger.info(
            "💰 [PAPER_TRADE_SETTLED] symbol=%s side=%s entry=%.6f exit=%.6f qty=%.4f pnl=%.4f bal=%.2f peak=%.2f dd=%.2f%% max_dd=%.2f%% reason=%s",
            symbol, side, entry_price, exit_price, qty, realized_pnl,
            self.current_balance, self.peak_balance, current_dd * 100, self.max_drawdown_pct * 100, reason,
        )
        return record

    def _append_to_jsonl(self, record: PaperTradeRecord) -> None:
        """Append trade settlement record to JSONL log file."""
        try:
            target_path = os.path.abspath(self.log_file_path)
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with open(target_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.error("Failed to append paper trade to %s: %s", self.log_file_path, exc)

    def get_summary(self) -> Dict[str, Any]:
        """Return a structured performance summary dictionary."""
        win_rate = (self.winning_trades / self.total_trades * 100.0) if self.total_trades > 0 else 0.0
        return {
            "initial_balance": round(self.initial_balance, 2),
            "current_balance": round(self.current_balance, 2),
            "peak_balance": round(self.peak_balance, 2),
            "max_drawdown_pct": round(self.max_drawdown_pct * 100, 2),
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "breakeven_trades": self.breakeven_trades,
            "win_rate_pct": round(win_rate, 2),
            "total_realized_pnl": round(self.total_realized_pnl, 4),
        }
