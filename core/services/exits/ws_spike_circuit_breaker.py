"""Symmetric, tick-time liquidation guard for violent one-minute spikes."""
import math

SPIKE_CANDLE_MOVE_PCT = 0.012
SPIKE_COOLDOWN_BARS = 3


def spike_circuit_evidence(position, frame, price, quote_ms=None):
    if not isinstance(position, dict) or frame is None or len(frame) < 1:
        return None
    try:
        side = str(position.get('side') or '').upper()
        price = float(price)
        stamp = float(quote_ms) if quote_ms is not None else None
        if side not in ('LONG', 'SHORT') or not math.isfinite(price) or price <= 0:
            return None
        row = frame.iloc[-1]
        bar_ms = float(row['timestamp'])
        now_ms = stamp if stamp is not None else bar_ms
        minute_ms = math.floor(now_ms / 60000) * 60000
        # A live row supplies the real minute open; otherwise the last closed
        # close is the best available open proxy for the forming minute.
        if bar_ms == minute_ms and not bool(row.get('is_closed', False)):
            minute_open = float(row['open'])
        elif bar_ms == minute_ms - 60000:
            minute_open = float(row['close'])
        else:
            return None
        upper = float(row.get('kc_upper') or 0.0)
        lower = float(row.get('kc_lower') or 0.0)
        if not math.isfinite(minute_open) or minute_open <= 0:
            return None
        if side == 'SHORT':
            # KC outer-band excursions alone do not end a wave while its
            # midline direction is unchanged. Keep only true shock/loss trips.
            band_hit = False
            minute_move = (price - minute_open) / minute_open
        else:
            band_hit = False
            minute_move = (minute_open - price) / minute_open
        entry = float(position.get('entry_price') or 0.0)
        qty = abs(float(position.get('qty') or position.get('quantity') or 0.0))
        balance = float(position.get('account_balance') or 0.0)
        current_gross = (price - entry) * qty * (1 if side == 'LONG' else -1)
        loss_trip = balance > 0 and current_gross <= -(balance * 0.025)
        if band_hit or minute_move >= SPIKE_CANDLE_MOVE_PCT or loss_trip:
            return {'side': side, 'bar_ms': int(minute_ms), 'price': price,
                    'upper': upper, 'lower': lower, 'minute_open': minute_open,
                    'minute_move_pct': minute_move * 100.0,
                    'current_gross_pnl': current_gross,
                    'account_balance': balance,
                    'cause': ('KC_BAND_BREAK' if band_hit else
                              'ONE_MINUTE_MOVE' if minute_move >= SPIKE_CANDLE_MOVE_PCT
                              else 'ACCOUNT_LOSS_2_5_PERCENT')}
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return None
    return None


def cooldown_problem(account, symbol, frame):
    try:
        state = getattr(account, 'entry_filter_last', {})
        cooldowns = state.get('ws_spike_cooldown', {}) if isinstance(state, dict) else {}
        exit_bar = int(cooldowns.get(symbol, 0))
        if exit_bar <= 0:
            return None
        from core.services.candle_data import closed_entry_candles
        closed = closed_entry_candles(frame)
        if closed.empty:
            return 'BLOCKED_WS_SPIKE_COOLDOWN'
        last_bar = int(float(closed.iloc[-1]['timestamp']))
        if last_bar < exit_bar + SPIKE_COOLDOWN_BARS * 60000:
            return 'BLOCKED_WS_SPIKE_COOLDOWN'
        cooldowns.pop(symbol, None)
        return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return 'BLOCKED_WS_SPIKE_COOLDOWN'
