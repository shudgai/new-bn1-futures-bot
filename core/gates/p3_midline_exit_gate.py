"""Shared, fail-closed confirmation for ordinary P3 KC midline exits."""

import math
from typing import Any, Dict, Optional

from core.services.candle_data import closed_entry_candles


def p3_midline_exit_evidence(
    frame: Any, side: str, frame_5m: Any = None, frame_15m: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return P3 evidence strictly from HTF (5m/15m) reversal without 1m noise."""
    side = str(side or "").upper()
    if side not in {"LONG", "SHORT"} or frame is None:
        return None
    try:
        from core.gates.htf_trend_lock import htf_reversal_evidence
        htf = htf_reversal_evidence(frame, side, frame_5m, frame_15m)
        if htf is None:
            return None
        return {
            "htf_only_p3": True,
            **htf,
        }
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
        return None
