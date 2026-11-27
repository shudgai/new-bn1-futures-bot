"""Proxy forwarding to core.services.strategies.unified_entry_strategy."""
from core.services.strategies.unified_entry_strategy import *
from core.services.strategies.unified_entry_strategy import (
    NORMAL_MA15_BIAS_MAX_ATR,
    TREND_FLIP_MA15_BIAS_MAX_ATR,
    validate_ma_alignment,
    evaluate_trend_flip_breakout_exemption,
    evaluate_ma15_bias_protection,
    evaluate_closed_entry,
    check_ma_cross_entry,
    UnifiedEntryStrategy,
)
