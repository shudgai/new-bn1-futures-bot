"""Real-time Binance Futures Derivative Data Service (Funding Rate & Open Interest)."""

from __future__ import annotations
import asyncio
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

from core.symbol_aliases import to_binance_usdm_symbol

logger = logging.getLogger("uvicorn.error")


class MarketDerivativeService:
    """Provides cached, asynchronous real-time Funding Rate and 5m Open Interest change rates."""

    def __init__(self, cache_ttl_seconds: float = 20.0):
        self.cache_ttl_seconds = cache_ttl_seconds
        self._funding_rates: Dict[str, Dict[str, Any]] = {}
        self._open_interests: Dict[str, Dict[str, Any]] = {}
        self._oi_changes: Dict[str, float] = {}
        self._last_fetch_ts: Dict[str, float] = {}
        self._fetch_lock = asyncio.Lock()

    async def get_metrics(
        self,
        exchange: Any,
        symbol: str,
    ) -> Tuple[float, float, float]:
        """Fetch funding rate, 5m OI change percentage, and current OI amount.

        Returns:
            Tuple of (funding_rate, oi_change_pct, current_oi)
        """
        now = time.time()
        last_ts = self._last_fetch_ts.get(symbol, 0.0)

        # Return cached metrics if within TTL
        if (now - last_ts) < self.cache_ttl_seconds and symbol in self._funding_rates:
            fr = float(self._funding_rates[symbol].get("rate", 0.0))
            oi_chg = float(self._oi_changes.get(symbol, 0.0))
            curr_oi = float(self._open_interests.get(symbol, {}).get("amount", 0.0))
            return fr, oi_chg, curr_oi

        if not exchange:
            return 0.0, 0.0, 0.0

        async with self._fetch_lock:
            # Recheck cache after acquiring lock
            now = time.time()
            if (now - self._last_fetch_ts.get(symbol, 0.0)) < self.cache_ttl_seconds and symbol in self._funding_rates:
                fr = float(self._funding_rates[symbol].get("rate", 0.0))
                oi_chg = float(self._oi_changes.get(symbol, 0.0))
                curr_oi = float(self._open_interests.get(symbol, {}).get("amount", 0.0))
                return fr, oi_chg, curr_oi

            market_sym = to_binance_usdm_symbol(symbol)
            funding_rate = float(self._funding_rates.get(symbol, {}).get("rate", 0.0))
            curr_oi = float(self._open_interests.get(symbol, {}).get("amount", 0.0))
            oi_change_pct = float(self._oi_changes.get(symbol, 0.0))

            try:
                # 1. Fetch funding rate
                if hasattr(exchange, "fetch_funding_rate"):
                    fr_data = await exchange.fetch_funding_rate(market_sym)
                    if fr_data and "fundingRate" in fr_data:
                        funding_rate = float(fr_data["fundingRate"] or 0.0)
                        self._funding_rates[symbol] = {
                            "rate": funding_rate,
                            "timestamp": fr_data.get("fundingTimestamp") or int(now * 1000),
                        }

                # 2. Fetch Open Interest (prefer 5m history for accurate trend)
                if hasattr(exchange, "fetch_open_interest_history"):
                    try:
                        oi_hist = await exchange.fetch_open_interest_history(market_sym, timeframe="5m", limit=3)
                        if oi_hist and len(oi_hist) >= 2:
                            curr_oi = float(oi_hist[-1].get("openInterestAmount") or 0.0)
                            prev_oi = float(oi_hist[-2].get("openInterestAmount") or 0.0)
                            if prev_oi > 0:
                                oi_change_pct = (curr_oi - prev_oi) / prev_oi
                            self._open_interests[symbol] = {"amount": curr_oi, "timestamp": int(now * 1000)}
                            self._oi_changes[symbol] = oi_change_pct
                    except Exception as hist_err:
                        # Fallback to single fetch_open_interest
                        if hasattr(exchange, "fetch_open_interest"):
                            oi_data = await exchange.fetch_open_interest(market_sym)
                            if oi_data and "openInterestAmount" in oi_data:
                                new_oi = float(oi_data["openInterestAmount"] or 0.0)
                                prev_oi = self._open_interests.get(symbol, {}).get("amount", new_oi)
                                if prev_oi > 0 and new_oi != prev_oi:
                                    oi_change_pct = (new_oi - prev_oi) / prev_oi
                                curr_oi = new_oi
                                self._open_interests[symbol] = {"amount": curr_oi, "timestamp": int(now * 1000)}
                                self._oi_changes[symbol] = oi_change_pct
                elif hasattr(exchange, "fetch_open_interest"):
                    oi_data = await exchange.fetch_open_interest(market_sym)
                    if oi_data and "openInterestAmount" in oi_data:
                        new_oi = float(oi_data["openInterestAmount"] or 0.0)
                        prev_oi = self._open_interests.get(symbol, {}).get("amount", new_oi)
                        if prev_oi > 0 and new_oi != prev_oi:
                            oi_change_pct = (new_oi - prev_oi) / prev_oi
                        curr_oi = new_oi
                        self._open_interests[symbol] = {"amount": curr_oi, "timestamp": int(now * 1000)}
                        self._oi_changes[symbol] = oi_change_pct

                self._last_fetch_ts[symbol] = now
            except Exception as exc:
                logger.warning("⚠️ [DERIVATIVE_METRICS_WARN] %s fetch failed: %s (using cached values)", symbol, exc)

            return funding_rate, oi_change_pct, curr_oi


# Singleton provider instance
derivative_service = MarketDerivativeService(cache_ttl_seconds=20.0)
